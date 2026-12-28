"""Import a legacy library without mutating it or guessing CRM identity links."""
import copy
import hashlib
import shutil
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5
from knowledge_document import atomic_bytes, atomic_json, read_document, render_document
from data_sources.ownership import metadata
from data_sources.storage import GenerationStore, read_json


def import_library(source, root, builder):
    source = Path(source).resolve()
    source_kb = source / "Product_KB"
    if not source_kb.is_dir():
        raise ValueError("Legacy source must contain Product_KB")
    store = GenerationStore(root)
    if source == store.root or source.is_relative_to(store.root):
        raise ValueError("Legacy source must be independent of destination")
    originals = {p.relative_to(source_kb).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                 for p in source_kb.rglob("*") if p.is_file()}
    with store.lock():
        candidate, previous = store.candidate()
        existing = {}
        source_codes = set()
        for p in (candidate / "Product_KB").rglob("product.md"):
            doc = read_document(p)
            if doc.get("ProductID"):
                existing[doc["ProductID"]] = p
            if doc.get("CRM_Source"):
                source_codes.add(str(doc.get("SKU_ID") or "").casefold())
        imported, conflicts, paths = 0, [], []
        for p in sorted(source_kb.rglob("product.md")):
            if not p.resolve().is_relative_to(source_kb):
                raise ValueError("Legacy document escaped source library")
            old = read_document(p)
            relative = p.relative_to(source)
            ident = old.get("ProductID") or str(uuid5(NAMESPACE_URL, "legacy-path/" + relative.as_posix()))
            if ident in existing:
                conflicts.append({"product_id": ident, "reason": "ALREADY_IMPORTED_PRESERVE_RAG_EDITS"})
                continue
            dest = candidate / "Product_KB/legacy-products" / p.parent.relative_to(source_kb)
            if dest.exists():
                raise ValueError("Destination library folder collision")
            shutil.copytree(p.parent, dest)
            doc = copy.deepcopy(old)
            doc["ProductID"] = ident
            doc["Legacy_Source"] = {"kind": "original_product_kb", "document": relative.as_posix()}
            policies = doc.setdefault("Field_Ownership", {})
            for field in doc:
                if field != "Field_Ownership" and field not in policies:
                    policies[field] = metadata(field, "manual", "legacy", "legacy_preserved_not_current_quote_verification")
            policies["$markdown"] = metadata("$markdown", "manual", "legacy", "preserved")
            atomic_bytes(dest / "product.md", render_document(doc).encode())
            for key, value in old.items():
                assert doc[key] == value
            assert doc.body == old.body
            if str(doc.get("SKU_ID") or "").casefold() in source_codes:
                conflicts.append({"product_id": ident, "sku": doc["SKU_ID"],
                                  "reason": "LEGACY_CRM_CODE_MATCH_IDENTITY_REVIEW_REQUIRED"})
            paths.append({"product_id": ident, "relative_document": (dest / "product.md").relative_to(candidate).as_posix()})
            existing[ident] = dest
            imported += 1
        unchanged = all(hashlib.sha256((source_kb / rel).read_bytes()).hexdigest() == digest for rel,digest in originals.items())
        if not unchanged:
            raise RuntimeError("Legacy source changed during import")
        report = {"kind": "legacy_library_import", "imported_products": imported, "source_files_unchanged": unchanged,
                  "preserved_original_fields_and_body": True, "conflicts": conflicts, "documents": paths}
        if not imported:
            return {**report, "status": "NO_CHANGE"}
        atomic_json(candidate / "_State/legacy-import.json", report)
        build = builder(candidate)
        generation = store.publish(candidate, previous, build, report)
        return {**report, "status": "PUBLISHED_WITH_REVIEW" if conflicts else "PUBLISHED",
                "generation_id": generation, "index": build}


def main():
    import argparse,json
    from data_sources.index_builder import ExistingIndexBuilder
    parser = argparse.ArgumentParser()
    parser.add_argument("--source",type=Path,required=True)
    parser.add_argument("--root",type=Path,required=True)
    parser.add_argument("--model-dir",type=Path,required=True)
    args=parser.parse_args()
    print(json.dumps(import_library(args.source,args.root,ExistingIndexBuilder(args.model_dir)),ensure_ascii=False))


if __name__ == "__main__":
    main()
