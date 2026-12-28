"""Complete-snapshot diff synchronization, with no CRM SQL in Core."""
import base64
import copy
import hashlib
import json
from collections import Counter
from datetime import datetime, timezone
from uuid import NAMESPACE_URL, uuid4, uuid5
from knowledge_document import ProductDocument, atomic_bytes, atomic_json, read_document, render_document, field_diff
from data_sources.ownership import RAG_FIELDS, metadata, merge_source, complete_ownership
from data_sources.storage import GenerationStore, read_json


def now():
    return datetime.now(timezone.utc).isoformat()


def signature(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, default=str, allow_nan=False).encode()).hexdigest()


def product_id(source_id, external_id):
    return str(uuid5(NAMESPACE_URL, source_id + "/" + external_id))


def map_product(record, folder):
    image_ref, issue = None, None
    image = record.get("image")
    if image is not None:
        try:
            blob = base64.b64decode(image["base64"], validate=True)
            if len(blob) > 1024 * 1024 or hashlib.sha256(blob).hexdigest() != image["sha256"]:
                raise ValueError("Image hash or length mismatch")
            fmt = image["format"]
            if not ((fmt == "jpeg" and blob.startswith(b"\xff\xd8\xff")) or
                    (fmt == "png" and blob.startswith(b"\x89PNG\r\n\x1a\n"))):
                raise ValueError("Unsupported image content")
            image_ref = "images/" + image["sha256"] + (".jpg" if fmt == "jpeg" else ".png")
            atomic_bytes(folder / image_ref, blob)
        except (KeyError, ValueError, TypeError):
            issue = "IMAGE_FETCH_FAILED"
    mapped = {"Product_Name": record.get("name"), "Source_Basics": record.get("base") or {},
              "Specifications": record.get("specifications") or [], "Main_Image": image_ref,
              "Source_Status": record.get("raw_status") or {}}
    offers = record.get("verified_offers") or []
    if offers:
        required = {"Factory_Name", "OfferID", "Currency", "Unit", "Verified_At", "Source_Reference"}
        if any(not required <= set(o) or o.get("Verification_Status") != "approved" or o.get("Price") is None for o in offers):
            raise ValueError("Factory offer lacks current reviewed provenance")
        mapped["Factory_Offers"] = copy.deepcopy(offers)
    return mapped, issue


class SyncEngine:
    def __init__(self, root, index_builder):
        self.store, self.index_builder = GenerationStore(root), index_builder

    def synchronize(self, batch):
        if not isinstance(batch, dict) or batch.get("complete") is not True:
            raise ValueError("Incomplete source snapshot")
        records = batch.get("products")
        if not isinstance(records, list) or len(records) != batch.get("total_products"):
            raise ValueError("Source count mismatch")
        source_id = batch.get("source_id")
        if not isinstance(source_id, str) or not source_id or len(source_id) > 200:
            raise ValueError("Invalid source identity")
        ids = [r.get("external_id") for r in records]
        if any(not isinstance(i, str) or not i or len(i) > 200 for i in ids) or len(set(ids)) != len(ids):
            raise ValueError("Duplicate or invalid source ProductID")
        content_signature = signature({"source": source_id, "mapping": batch["mapping_version"], "products": records, "policy_version": "2.0.1"})
        report = {"started_at": now(), "source_id": source_id, "source_snapshot": batch["snapshot_id"],
            "total_products": len(records), "added": 0, "updated": 0, "unchanged": 0, "disabled": 0,
            "source_missing": 0, "failed": 0, "conflicts": [], "warnings": [],
            "manual_knowledge_preserved": True, "index": None}
        report_path = self.store.root / "_Sync" / uuid4().hex / "report.json"
        atomic_json(report_path.parent / "source-snapshot.json", batch)
        with self.store.lock():
            current = self.store.current()
            states = read_json(current / "_State/sources.json", {})
            if states.get(source_id, {}).get("signature") == content_signature:
                report.update(status="NO_CHANGE", unchanged=len(records), generation_id=current.name, finished_at=now(),
                              conflicts=read_json(current / "_State/exceptions.json", []))
                atomic_json(report_path, report)
                return report
            candidate, previous = self.store.candidate()
            entities = read_json(candidate / "_State/entities.json", {})
            baselines = read_json(candidate / "_State/baselines.json", {})
            baseline = baselines.get(source_id, {})
            mapping = entities.setdefault(source_id, {})
            legacy_skus = set()
            prior_source_codes = {}
            for path in (candidate / "Product_KB").rglob("product.md"):
                doc = read_document(path)
                if not doc.get("CRM_Source"):
                    legacy_skus.add(str(doc.get("SKU_ID", "")).casefold())
                elif doc["CRM_Source"].get("source_id") == source_id:
                    prior_source_codes.setdefault(str(doc.get("SKU_ID", "")).casefold(), set()).add(doc["CRM_Source"]["external_id"])
            codes = Counter(str(r.get("sku") or "").strip().casefold() for r in records)
            changes = []
            for record in records:
                external = record["external_id"]
                internal = mapping.get(external) or product_id(source_id, external)
                folder = candidate / "Product_KB/source-products" / internal
                path = folder / "product.md"
                old = read_document(path) if path.exists() else None
                sku = str(record.get("sku") or "").strip()
                if old is None and sku.casefold() in legacy_skus:
                    report["conflicts"].append({"external_id": external, "reason": "UNBOUND_LEGACY_SKU"})
                    report["failed"] += 1
                    continue
                if old is None and prior_source_codes.get(sku.casefold(), set()) - set(ids):
                    report["conflicts"].append({"external_id": external, "reason": "POSSIBLE_RECREATION_REVIEW_REQUIRED"})
                    report["failed"] += 1
                    continue
                if old is not None and sku and sku != old.get("SKU_ID"):
                    report["conflicts"].append({"external_id": external, "reason": "SKU_RENAMED_REVIEW_REQUIRED",
                        "previous_sku": old.get("SKU_ID"), "incoming_sku": sku})
                    report["failed"] += 1
                    continue
                if codes[sku.casefold()] > 1 or not sku:
                    report["warnings"].append({"external_id": external, "code": "NONUNIQUE_OR_BLANK_SKU_STABLE_ID_USED"})
                mapped, issue = map_product(record, folder)
                if old is not None and old.get("Main_Image") and record.get("image") is None:
                    issue = "SOURCE_IMAGE_MISSING_REVIEW_REQUIRED"
                if issue:
                    report["conflicts"].append({"external_id": external, "field": "Main_Image", "reason": issue})
                new = old is None
                if new:
                    old = ProductDocument({"ProductID": internal, "SKU_ID": sku or "SOURCE-" + internal,
                        "CRM_Source": {"source_id": source_id, "external_id": external}, "Product_Category": "未分类",
                        "Factory_Offers": [], "Knowledge_Only": True, "Lifecycle": "active", "Function_Tags": [],
                        "Scenario_Tags": [], "Special_Features": [], "Performance_Attributes": {}, "Knowledge_Entries": [],
                        "Field_Ownership": {}})
                    policy = old["Field_Ownership"]
                    policy["SKU_ID"] = metadata("SKU_ID", "crm", source_id, "immutable_source_binding")
                    policy["Factory_Offers"] = metadata("Factory_Offers", "crm", source_id, "review_required")
                    for field in RAG_FIELDS:
                        policy[field] = metadata(field, "rag", "rag", "derived_or_reviewed")
                    policy["Knowledge_Entries"] = metadata("Knowledge_Entries", "manual", "manual", "review_required")
                merged, conflicts, diff = merge_source(old, mapped, baseline.get(external, {}), source_id)
                complete_ownership(merged)
                diff = field_diff(old, merged)
                report["added" if new else "updated" if diff else "unchanged"] += 1
                merged["Knowledge_Only"] = not bool(merged.get("Factory_Offers"))
                if record.get("disabled_verified") is True:
                    merged["Lifecycle"] = "disabled"
                    report["disabled"] += 1
                if old.body != merged.body or old.get("Knowledge_Entries") != merged.get("Knowledge_Entries"):
                    raise AssertionError("CRM modified manual knowledge")
                report["conflicts"].extend({"external_id": external, **c} for c in conflicts)
                if diff:
                    merged["Knowledge_Updated_At"] = now()
                complete_ownership(merged)
                atomic_bytes(path, render_document(merged).encode())
                mapping[external] = internal
                if not conflicts:
                    baseline[external] = mapped
                changes.extend({"product_id": internal, **c} for c in diff)
            for external in sorted(set(mapping) - set(ids)):
                report["source_missing"] += 1
                report["conflicts"].append({"external_id": external, "reason": "SOURCE_MISSING_REVIEW_REQUIRED"})
            baselines[source_id] = baseline
            states[source_id] = {"signature": content_signature, "snapshot_id": batch["snapshot_id"],
                "mapping_version": batch["mapping_version"], "synchronized_at": now()}
            for name, value in (("entities", entities), ("baselines", baselines), ("sources", states),
                                ("change-set", {"changes": changes, "source_snapshot": batch["snapshot_id"]}),
                                ("exceptions", report["conflicts"])):
                atomic_json(candidate / "_State" / (name + ".json"), value)
            try:
                report["index"] = self.index_builder(candidate)
                report.update(status="PUBLISHED_WITH_REVIEW" if report["conflicts"] else "PUBLISHED", finished_at=now())
                report["generation_id"] = candidate.name
                atomic_json(report_path, {**report, "status": "VALIDATED_PENDING_PUBLICATION"})
                self.store.publish(candidate, previous, report["index"], report)
            except Exception as exc:
                report.update(status="FAILED_NOT_PUBLISHED", finished_at=now(), error=type(exc).__name__)
                atomic_json(report_path, report)
                raise
            try:
                atomic_json(report_path, report)
            except OSError:
                report["warnings"].append({"code": "REPORT_WRITE_FAILED_AFTER_PUBLICATION"})
            return report
