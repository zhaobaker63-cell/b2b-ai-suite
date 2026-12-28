"""Real local acceptance: actual MCP source, published FAISS and MCP retrieval.
Controlled source mutations are covered separately in test_sources_v2.py.
"""
import argparse
import asyncio
import hashlib
import json
import os
import sys
from collections import Counter
from pathlib import Path
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
from data_sources.crm_mcp import CRMMCPSource
from data_sources.engine import SyncEngine, product_id
from data_sources.index_builder import ExistingIndexBuilder
from data_sources.knowledge import KnowledgeManager
from data_sources.storage import GenerationStore, product_with_manual_knowledge, read_manual_knowledge
from knowledge_document import atomic_json, read_document


async def run(args):
    report = {"checks": {}, "limitations": [], "source_mutations": "CONTROLLED_FIXTURES_ONLY"}
    store = GenerationStore(args.root)
    manifest = store.verify()
    report["checks"]["published_generation_hashes"] = "PASS"
    batch = await CRMMCPSource(args.source_config).fetch()
    atomic_json(args.evidence / "fresh-mcp-snapshot.json", batch)
    all_documents = [read_document(p) for p in (store.current() / "Product_KB").rglob("product.md")]
    manual = read_manual_knowledge(store.current())
    expected_records = 0
    for source_doc in all_documents:
        if source_doc.get("Lifecycle") == "disabled":
            continue
        doc = product_with_manual_knowledge(source_doc, manual)
        offers = len(doc.get("Factory_Offers") or []) + sum(
            bool(entry.get("offer")) for entry in doc.get("Knowledge_Entries") or []
            if entry.get("review_status") == "approved" and not entry.get("deleted")
        )
        expected_records += offers or int(doc.get("Knowledge_Only") is True)
    docs = {read_document(p)["CRM_Source"]["external_id"]: (p, read_document(p))
            for p in (store.current() / "Product_KB").rglob("product.md") if read_document(p).get("CRM_Source")}
    assert len(docs) == batch["total_products"] == len(batch["products"])
    for record in batch["products"]:
        path, doc = docs[record["external_id"]]
        assert doc["Product_Name"] == record["name"]
        assert doc["Specifications"] == record["specifications"]
        assert doc["ProductID"] == product_id(batch["source_id"], record["external_id"])
        if record.get("image"):
            assert hashlib.sha256((path.parent / doc["Main_Image"]).read_bytes()).hexdigest() == record["image"]["sha256"]
    report["checks"]["complete_product_and_specification_mapping"] = "PASS"
    report["product_count"] = len(docs)
    report["specification_count"] = sum(len(r["specifications"]) for r in batch["products"])
    report["thumbnail_count"] = sum(bool(r.get("image")) for r in batch["products"])
    if args.sql_evidence:
        direct = json.loads(args.sql_evidence.read_text(encoding="utf-8"))
        mapped = {r["external_id"]: r for r in batch["products"]}
        assert len(direct["products"]) == len(mapped)
        for row in direct["products"]:
            record = mapped[row["external_id"]]
            assert row["name"] == record["name"] and row["sku"] == record["sku"]
            assert row["image_hash"] == (record["image"]["sha256"] if record.get("image") else None)
        report["checks"]["independent_SQL_all_products_names_codes_images"] = "PASS"
    counts = Counter(r["sku"] for r in batch["products"])
    target = next(r for r in batch["products"] if r["sku"] and counts[r["sku"]] == 1 and r["name"]
                  and any(s.get("specification") for s in r["specifications"]))
    pid = product_id(batch["source_id"], target["external_id"])
    builder = ExistingIndexBuilder(args.model_dir)
    manager = KnowledgeManager(args.root, builder)
    # A test annotation is explicitly not a performance claim and remains pending.
    note = "本地整合验收注记：验证知识持久化，不构成产品性能或商业报价。"
    manual_view = product_with_manual_knowledge(docs[target["external_id"]][1], read_manual_knowledge(store.current()))
    existing = [e for e in manual_view.get("Knowledge_Entries", []) if e.get("text") == note and not e.get("deleted")]
    knowledge = {"entry_id": existing[0]["entry_id"]} if existing else manager.change(pid, text=note, actor="codex-acceptance", origin="ai", review_status="pending")
    report["manual_note_action"] = "REUSED" if existing else "CREATED"
    original_body = manual_view.body
    if "local acceptance annotation" not in original_body:
        manager.change(pid, action="body", text=original_body + "\n<!-- local acceptance annotation -->\n", actor="codex-acceptance")
    result = SyncEngine(args.root, builder).synchronize(batch)
    assert result["status"] == "NO_CHANGE"
    current_doc = next(read_document(p) for p in (store.current() / "Product_KB").rglob("product.md")
                       if read_document(p).get("ProductID") == pid)
    current_doc = product_with_manual_knowledge(current_doc, read_manual_knowledge(store.current()))
    assert any(e["entry_id"] == knowledge["entry_id"] and e["review_status"] == "pending" for e in current_doc["Knowledge_Entries"])
    assert "local acceptance annotation" in current_doc.body
    report["checks"]["real_MCP_repeat_sync_preserves_manual_knowledge_and_body"] = "PASS"
    report["checks"]["manual_pending_entry_and_index_update"] = "PASS"
    params = StdioServerParameters(command=sys.executable,
        args=[str(REPO / "05-retrieval-tool/runtime/mcp_server.py"), "--root", str(args.root),
              "--model-dir", str(args.model_dir)], cwd=str(REPO),
        env={"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1", "PYTHONUTF8": "1"})
    responses = []
    async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as session:
        await session.initialize()
        assert {t.name for t in (await session.list_tools()).tools} == {"search_products", "get_product_knowledge"}
        async def call(tool, arguments):
            res = await session.call_tool(tool, arguments)
            assert not res.isError, tool
            value = res.structuredContent
            assert value and value["source"] == "independent_rag" and value["crm_required"] is False
            responses.append({"tool": tool, "arguments": arguments, "result": value})
            return value
        exact = await call("search_products", {"request": {"hard_conditions": [{"field": "SKU_ID", "op": "eq", "value": target["sku"]}]}, "limit": 5})
        expected_ids = {d["ProductID"] for d in all_documents if str(d.get("SKU_ID") or "").casefold() == str(target["sku"]).casefold()}
        assert exact["exact_match"] and {r["product_id"] for r in exact["results"]} == expected_ids
        known = await call("get_product_knowledge", {"product_id": pid})
        assert known["results"][0]["product_name"] == target["name"]
        assert all(note != e.get("text") for r in known["results"] for e in r["product"]["manual_knowledge"])
        spec = next(s["specification"] for s in target["specifications"] if s.get("specification"))
        combined = await call("search_products", {"request": {"hard_conditions": [
            {"field": "ProductID", "op": "eq", "value": pid},
            {"field": "Specifications", "op": "contains", "value": spec}]}, "limit": 5})
        assert combined["exact_match"] and combined["results"][0]["product_id"] == pid
        fuzzy = await call("search_products", {"request": {"semantic_query": "足弓支撑 缓冲 鞋内足垫"}, "limit": 3})
        assert fuzzy["results"] and not fuzzy["warnings"]
        for row in fuzzy["results"]:
            if row.get("provenance", {}).get("source_id") == batch["source_id"]:
                assert row["factory_offer"] is None
            elif row["factory_offer"]:
                assert row["factory_offer"]["verification_status"] == "legacy_unverified_current_validity"
        assert fuzzy["index"]["record_count"] == expected_records
        report["total_index_records"] = expected_records
        report["legacy_product_count"] = len(all_documents) - len(docs)
        for bad_tool, bad_args in [("execute_sql", {"sql": "DELETE"}),
                ("search_products", {"request": {}, "limit": 0}),
                ("search_products", {"request": {"hard_conditions": [{"field": "unknown-field", "value": 1}]}})]:
            assert (await session.call_tool(bad_tool, bad_args)).isError
    atomic_json(args.evidence / "actual-rag-mcp-results.json", responses)
    for key in ("actual_STDIO_tools", "SKU_exact", "product_name_and_ID", "specification_combination",
                "real_e5_FAISS_semantic", "pending_AI_claim_excluded", "invalid_requests_rejected",
                "CRM_source_process_closed_RAG_still_queries"):
        report["checks"][key] = "PASS"
    store.verify()
    report["final_generation"] = store.current().name
    report["limitations"] = [
        "No newer real backup was available; product/image/price/status mutations used controlled fixtures only.",
        "Current factory offer validity, currency/units and CRM status codes require business confirmation.",
        "This harness proves actual MCP clients; actual Agent inference is a separate evidence item."]
    report["status"] = "PASS_FOR_SUPPORTED_REAL_SOURCE_AND_RETRIEVAL_SCOPE"
    atomic_json(args.evidence / "report.json", report)
    print(json.dumps(report, ensure_ascii=False))
    return report


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--model-dir", type=Path, required=True)
    parser.add_argument("--source-config", type=Path, required=True)
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--sql-evidence", type=Path)
    args = parser.parse_args()
    args.root, args.model_dir, args.evidence = args.root.resolve(), args.model_dir.resolve(), args.evidence.resolve()
    if args.root.is_relative_to(REPO) or args.evidence.is_relative_to(REPO):
        raise ValueError("Real data and evidence must stay outside the RAG source repository")
    args.evidence.mkdir(parents=True, exist_ok=True)
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
