"""Bridge the existing Excel/CSV candidate commit into versioned publication."""
import os
from contextlib import contextmanager
from data_sources.storage import GenerationStore
from knowledge_document import atomic_json


@contextmanager
def environment_root(root):
    from profiles.profile_loader import load_company_profile
    names = set(load_company_profile().get("runtime", {}).get("product_data_env", {}).values()) | {"PRODUCT_DATA_ROOT"}
    saved = {name: os.environ.get(name) for name in names if isinstance(name, str)}
    try:
        for name in saved:
            os.environ[name] = str(root)
        yield
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def commit_existing(plan, root, builder=None):
    from maintenance import build_plan, commit_plan
    from data_sources.index_builder import ExistingIndexBuilder
    store = GenerationStore(root)
    builder = builder or ExistingIndexBuilder()
    with store.lock():
        active = store.current()
        # Guard the exact original preview before cloning.
        from knowledge_document import digest
        for item in plan["products"]:
            if digest(item["product_md"]) != item["expected_sha256"]:
                raise RuntimeError("Product changed since preview")
        candidate, previous = store.candidate()
        with environment_root(candidate):
            rebuilt = build_plan(plan["candidate_data"])
            result = commit_plan(rebuilt, update_index=False)
        if not result["committed_change_count"]:
            return result
        index = builder(candidate)
        report = {"kind": "legacy_candidate", "changes": plan["changes"]}
        generation = store.publish(candidate, previous, index, report)
        return {**result, "generation_id": generation, "index_update": index}
