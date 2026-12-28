"""One-time local migration preserving every legacy document and media file."""
from uuid import NAMESPACE_URL, uuid5
from knowledge_document import atomic_bytes, read_document, render_document
from data_sources.ownership import metadata
from data_sources.storage import GenerationStore


def migrate_legacy(root, builder):
    store = GenerationStore(root)
    with store.lock():
        candidate, previous = store.candidate()
        count = 0
        seen = set()
        for path in (candidate / "Product_KB").rglob("product.md"):
            doc = read_document(path)
            sku = str(doc.get("SKU_ID") or "")
            # Legacy identity comes from the pre-existing SKU path, never a CRM name match.
            ident = doc.get("ProductID") or str(uuid5(NAMESPACE_URL, "legacy-path/" + path.relative_to(candidate).as_posix()))
            if ident in seen:
                raise ValueError("Duplicate legacy ProductID")
            seen.add(ident)
            if not doc.get("ProductID"):
                doc["ProductID"] = ident
                doc.setdefault("Field_Ownership", {}).update({
                    field: metadata(field, "manual", "legacy", "legacy_preserved")
                    for field in doc if field not in {"ProductID", "Field_Ownership"}})
                atomic_bytes(path, render_document(doc).encode())
                count += 1
        build = builder(candidate)
        generation = store.publish(candidate, previous, build, {"kind": "legacy_migration", "migrated": count})
        return {"status": "PUBLISHED", "migrated": count, "generation_id": generation}
