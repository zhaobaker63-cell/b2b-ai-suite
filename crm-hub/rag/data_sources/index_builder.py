"""Use the existing 04 FAISS/e5 indexer; no alternative retrieval engine."""
import json
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


class ExistingIndexBuilder:
    def __init__(self, model_dir=None):
        self.model_dir = Path(model_dir).resolve() if model_dir else None

    def __call__(self, candidate):
        env = dict(os.environ, PRODUCT_DATA_ROOT=str(candidate), PYTHONUTF8="1")
        # Both names may exist in Company Profiles; avoid inherited path precedence.
        from profiles.profile_loader import load_company_profile
        runtime = load_company_profile().get("runtime", {})
        for logical, value in (("product_data_env", candidate), ("embedding_model_path_env", self.model_dir)):
            if value is not None:
                for name in runtime.get(logical, {}).values():
                    if isinstance(name, str):
                        env[name] = str(value)
        proc = subprocess.run([sys.executable, str(REPO / "04-search/runtime/update_index.py")],
            env=env, capture_output=True, text=True, encoding="utf-8", timeout=1800)
        if proc.returncode:
            # Output remains inside the private report, never an external log.
            raise RuntimeError("Existing indexer failed: " + proc.stderr[-2500:])
        result = json.loads(proc.stdout)
        if not result.get("ok"):
            raise ValueError("Existing indexer validation failed")
        return result
