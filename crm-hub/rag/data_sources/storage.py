"""Versioned local Product_KB publication, independent of any upstream service."""
import hashlib
import json
import os
import re
import shutil
from pathlib import Path
from uuid import uuid4
from knowledge_document import ProductDocument, atomic_json, writer_lock


MANUAL_KNOWLEDGE_FILE = Path("Manual_Knowledge/entries.json")
MANUAL_PRODUCT_FIELDS = ("Knowledge_Entries", "Knowledge_Updated_At", "Markdown_History")


def read_json(path, default=None):
    path = Path(path)
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else default


def read_manual_knowledge(generation):
    # 优先从数据根目录的独立真源读取；若无则回落读取当前 generation 内部投影
    data_root = Path(generation).parent.parent
    truth_file = data_root / "Manual_Knowledge" / "entries.json"
    if truth_file.is_file():
        records = read_json(truth_file, {})
    else:
        records = read_json(generation / MANUAL_KNOWLEDGE_FILE, {})
    if not isinstance(records, dict):
        raise ValueError("Invalid manual product knowledge store")
    return records


def product_with_manual_knowledge(document, records):
    record = records.get(document.get("ProductID"))
    if record is None:
        return document
    if record["source"] != (document.get("CRM_Source") or {}):
        raise ValueError("Manual knowledge source binding differs from the product master")
    fields = {key: record["fields"][key] for key in MANUAL_PRODUCT_FIELDS if key in record["fields"]}
    return ProductDocument({**document, **fields}, record.get("body", document.body))


def resolve_active(root):
    root = Path(root).resolve()
    pointer = read_json(root / "active.json")
    if pointer is None:
        return root
    ident = pointer.get("generation_id", "")
    if not re.fullmatch(r"[0-9a-f]{32}", ident):
        raise ValueError("Invalid knowledge generation")
    target = root / "_generations" / ident
    manifest = read_json(target / "manifest.json")
    if not manifest or manifest.get("status") != "VALIDATED" or manifest.get("generation_id") != ident:
        raise ValueError("Knowledge generation is not published and validated")
    if pointer.get("manifest_sha256") != hashlib.sha256((target / "manifest.json").read_bytes()).hexdigest():
        raise ValueError("Knowledge manifest changed")
    return target


def tree_hashes(folder):
    return {p.relative_to(folder).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(Path(folder).rglob("*")) if p.is_file() and p.name != "manifest.json"
            and "_Staging" not in p.relative_to(folder).parts}


class GenerationStore:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def lock(self):
        return writer_lock(self.root)

    def current(self):
        return resolve_active(self.root)

    def candidate(self):
        previous = self.current()
        ident = uuid4().hex
        candidate = self.root / "_generations" / ident
        candidate.mkdir(parents=True)
        for name in ("Product_KB", "Manual_Knowledge", "Search_Index", "_State"):
            source = previous / name
            if source.exists():
                shutil.copytree(source, candidate / name)
            else:
                (candidate / name).mkdir()
        return candidate, previous

    def publish(self, candidate, previous, build_result, report):
        if self.current() != previous:
            raise RuntimeError("Published generation changed during update")
        if not build_result.get("ok"):
            raise ValueError("Index validation failed; refusing publication")
        manifest = {"status": "VALIDATED", "generation_id": candidate.name,
                    "previous_generation": previous.name if previous.parent.name == "_generations" else None,
                    "files": tree_hashes(candidate), "index_validation": build_result, "report": report}
        atomic_json(candidate / "manifest.json", manifest)
        atomic_json(self.root / "active.json", {"generation_id": candidate.name,
            "manifest_sha256": hashlib.sha256((candidate / "manifest.json").read_bytes()).hexdigest()})
        return candidate.name

    def verify(self):
        target = self.current()
        manifest = read_json(target / "manifest.json")
        if manifest is None:
            raise ValueError("No published generation")
        if tree_hashes(target) != manifest["files"]:
            raise ValueError("Published knowledge or index changed")
        return manifest
