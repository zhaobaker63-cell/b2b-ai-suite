# Verification script for CRM-RAG Expert Agent Manifest
import os, sys, json
from pathlib import Path

pkg_dir = Path(__file__).resolve().parent.parent
project = pkg_dir.parent
manifest_path = pkg_dir / "AGENT_MANIFEST.json"

print("=== Verify: CRM-RAG Expert Agent Manifest ===")
print("Project Root:", project)

if not manifest_path.is_file():
    print("ERROR: AGENT_MANIFEST.json missing")
    sys.exit(1)

with open(manifest_path, "r", encoding="utf-8") as f:
    manifest = json.load(f)

print(f"Agent: {manifest.get('name')} ({manifest.get('version')})")
print(f"Isolation: {manifest.get('architecture_level')}")

# 1. Check Python Venvs
crm_py = project / "04-运行环境/runtime/crm-venv/Scripts/python.exe"
rag_py = project / "04-运行环境/runtime/rag-venv/Scripts/python.exe"
if not crm_py.is_file() or not rag_py.is_file():
    print("ERROR: Virtual environments missing in 04-运行环境")
    sys.exit(2)
print("PASS: Python venvs ready (crm-venv / rag-venv)")

# 2. Check Data Snapshot & RAG Truth
snapshot = project / "private/sqlite-v1/active.json"
rag_gen = project / "private/product-rag-v2/Product_Data/active.json"
truth = project / "private/product-rag-v2/Product_Data/Manual_Knowledge/entries.json"
if not snapshot.is_file() or not rag_gen.is_file() or not truth.is_file():
    print("ERROR: Active snapshot or manual knowledge truth missing")
    sys.exit(3)
print("PASS: Active SQLite snapshot, RAG generation and manual knowledge truth ready")

# 3. Check Private Skills
for skill in manifest.get("private_skills", []):
    s_file = pkg_dir / skill["path"] / "SKILL.md"
    if not s_file.is_file():
        print(f"ERROR: Private skill missing: {s_file}")
        sys.exit(4)
print(f"PASS: All {len(manifest.get('private_skills', []))} Agent-Private skills verified")

# 4. Check dynamic analysis guards and MCP declaration
crm = next((server for server in manifest.get("mcp_servers", []) if server.get("name") == "crm-ai-bridge-real"), None)
dynamic = manifest.get("operational_guards", {}).get("dynamic_analysis", {})
required_tools = {"describe_dynamic_analysis", "run_dynamic_analysis"}
if (not crm or crm.get("tools_count") != 24
        or set(crm.get("dynamic_analysis_tools", [])) != required_tools
        or dynamic.get("accepts_arbitrary_sql") is not False
        or dynamic.get("accepts_arbitrary_python") is not False
        or dynamic.get("currency_unit_auto_partition") is not True):
    print("ERROR: Dynamic analysis manifest or safety guards invalid")
    sys.exit(5)
if not (project / "01-核心代码/dynamic_analysis.py").is_file():
    print("ERROR: Dynamic analysis executor missing")
    sys.exit(6)
print("PASS: Dynamic analysis manifest, tools and safety guards verified")

print("=== Encapsulation verification completed with 100% success ===")
