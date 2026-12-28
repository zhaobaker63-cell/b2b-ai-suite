"""Platform-neutral 05 interface, using only the published RAG KB and index."""
import sys
from dataclasses import replace
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(REPO), str(REPO / "04-search/runtime"), str(Path(__file__).parent)]
from config import get_config
from hybrid_search import search
from normalize_request import normalize_request
from profiles.profile_loader import load_default_product_profile


class RetrievalService:
    def __init__(self, root, model_dir=None):
        self.root = Path(root).resolve()
        self.model_dir = Path(model_dir).resolve() if model_dir else None

    def query(self, request, limit=5):
        if not isinstance(request, dict) or type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("Invalid Search_Request or result limit")
        allowed_keys = {"product_category", "hard_conditions", "soft_conditions", "priority", "semantic_query"}
        if set(request) - allowed_keys:
            raise ValueError("Unknown Search_Request keys")
        import json
        if len(json.dumps(request, default=str)) > 16384:
            raise ValueError("Search_Request too large")
        normalized = normalize_request(request)
        known = {"ProductID", "product_id", "SKU_ID", "product_sku", "product_name", "product_category",
                 "source_id", "external_id",
                 "Factory_Name", "Material", "Material_Detail", "Price", "MOQ", "Size_System", "Size_Range",
                 "Price_Currency", "Price_Unit", "Price_Term",
                 "Function_Tags", "Scenario_Tags", "Special_Features", "Specifications"}
        known.update((load_default_product_profile().get("performance_attributes") or {}).keys())
        known = {k.casefold() for k in known}
        for group in ("hard_conditions", "soft_conditions", "priority"):
            if len(normalized[group]) > 30 or any(c["field"].casefold() not in known for c in normalized[group]):
                raise ValueError("Unsupported condition field or excessive conditions")
        cfg = get_config(self.root)
        if self.model_dir:
            cfg = replace(cfg, model_source=str(self.model_dir))
        result = search(normalized, top_k=limit, runtime_config=cfg)
        sku_condition = any(c["field"].casefold() in {"sku_id", "product_sku"} and c["op"] == "eq"
                            for c in normalized["hard_conditions"])
        if sku_condition and len({r.get("product_id") for r in result["results"]}) > 1:
            result["warnings"].append("SKU matches different stable ProductIDs; select ProductID and review source identity.")
        result["source"] = "independent_rag"
        result["crm_required"] = False
        return result

    def warmup(self):
        # Windows native FAISS/torch DLLs must load before the async stdio loop.
        from index_store import load_index
        from embedder import EmbeddingRuntime
        cfg = get_config(self.root)
        if self.model_dir:
            cfg = replace(cfg, model_source=str(self.model_dir))
        load_index(cfg)
        EmbeddingRuntime(cfg)._load()

    def product(self, product_id):
        if not isinstance(product_id, str) or len(product_id) > 200:
            raise ValueError("Use a stable ProductID")
        result = self.query({"hard_conditions": [{"field": "ProductID", "op": "eq", "value": product_id}]}, 50)
        if not result["exact_match"]:
            result["results"] = []
        return result
