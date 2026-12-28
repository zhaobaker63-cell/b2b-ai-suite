"""Controlled mutation regressions; distinct from real readonly CRM acceptance."""
import base64
import copy
import hashlib
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
from data_sources.engine import SyncEngine, product_id
from data_sources.knowledge import KnowledgeManager
from data_sources.storage import GenerationStore, product_with_manual_knowledge, read_json, read_manual_knowledge
from data_sources.ownership import merge_source, manual_guard
from knowledge_document import atomic_bytes, read_document, render_document
from product_loader import load_product_file
from ranking import condition_match


def batch():
    return {"source_id": "fixture-source", "snapshot_id": "fixture-v1", "mapping_version": "2",
        "complete": True, "total_products": 2, "products": [
            {"external_id": "1", "sku": "TEST-AB12", "name": "Fixture Support Pad", "base": {"revision": 1},
             "raw_status": {"active_raw": "unknown"}, "specifications": [{"specification": "EU 36-42"}]},
            {"external_id": "2", "sku": "TEST-CD12", "name": "Fixture Cushion Pad", "base": {}, "specifications": []}]}



class LegacyPublicationTests(unittest.TestCase):
    def test_real_xlsx_candidate_migration_and_versioned_commit_preserve_body(self):
        import os
        from unittest.mock import patch
        from openpyxl import Workbook
        from ingest_table import read_rows, build_candidate
        from maintenance import build_plan, commit_plan
        from data_sources.migration import migrate_legacy
        from common import category_dir
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"PRODUCT_DATA_ROOT": folder}):
            root = Path(folder)
            md = root / "Product_KB" / category_dir("示例品类") / "XLS-TEST" / "product.md"
            md.parent.mkdir(parents=True)
            md.write_text("---\nProduct_Category: 示例品类\nSKU_ID: XLS-TEST\nMain_Image: main.jpg\nUnknown: retained\nFactory_Offers:\n- Factory_Name: Fixture\n  Price: 1.5\n---\n# Preserve legacy body\n", encoding="utf-8")
            builder = Mock(return_value={"ok": True, "unit_fixture_builder": True})
            migrate_legacy(root, builder)
            first = GenerationStore(root).current()
            xlsx = root / "input.xlsx"
            book = Workbook()
            sheet = book.active
            sheet.append(["SKU", "工厂", "价格"])
            sheet.append(["XLS-TEST", "Fixture", "2.5"])
            book.save(xlsx)
            candidate = build_candidate(xlsx, read_rows(xlsx), "示例品类", None)
            for item in candidate["products"][0].get("Review_Items", []):
                item["status"] = "confirmed"
            plan = build_plan(candidate)
            with patch("data_sources.index_builder.ExistingIndexBuilder", return_value=builder):
                result = commit_plan(plan)
            active = GenerationStore(root).current()
            self.assertNotEqual(active, first)
            doc = read_document(next((active / "Product_KB").rglob("product.md")))
            self.assertEqual(doc["Factory_Offers"][0]["Price"], 2.5)
            self.assertEqual(doc["Unknown"], "retained")
            self.assertIn("Preserve legacy body", doc.body)
            GenerationStore(root).verify()


    def test_import_existing_library_preserves_original_and_keeps_identity_conflicts(self):
        from data_sources.import_library import import_library
        from knowledge_document import ProductDocument
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            source, destination = base / "old", base / "new"
            old = source / "Product_KB/sample_category/TEST-AB12/product.md"
            old.parent.mkdir(parents=True)
            document = ProductDocument({"SKU_ID":"TEST-AB12","Product_Category":"示例品类",
                "Main_Image":"main.jpg","Unknown":{"keep":False},
                "Factory_Offers":[{"Factory_Name":"Fixture","Price":3}]}, "# Legacy manual text\n")
            original = render_document(document).encode()
            old.write_bytes(original)
            builder = Mock(return_value={"ok":True,"unit_fixture_builder":True})
            SyncEngine(destination,builder).synchronize(batch())
            report = import_library(source,destination,builder)
            self.assertEqual(report["imported_products"],1)
            self.assertTrue(report["conflicts"])
            self.assertEqual(old.read_bytes(),original)
            current = GenerationStore(destination).current()
            legacy = read_document(next((current/"Product_KB/legacy-products").rglob("product.md")))
            self.assertEqual(legacy["Unknown"],document["Unknown"])
            self.assertEqual(legacy.body,document.body)
            self.assertNotEqual(legacy["ProductID"],product_id("fixture-source","1"))
            self.assertEqual(import_library(source,destination,builder)["status"],"NO_CHANGE")

    def test_all_skipped_regression_is_not_success(self):
        from regression_runner import run_suite
        import json
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "suite.json"
            path.write_text(json.dumps({"cases":[{"id":"disabled","enabled":False}]}),encoding="utf-8")
            result = run_suite(path)
            self.assertFalse(result["ok"])
            self.assertEqual(result["skipped"], 1)


class SourceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.builder = Mock(return_value={"ok": True, "unit_fixture_builder": True})
        self.engine = SyncEngine(self.root, self.builder)
        self.batch = batch()

    def docpath(self):
        return self.engine.store.current() / "Product_KB/source-products" / product_id("fixture-source", "1") / "product.md"

    def test_full_repeat_incremental_and_manual_knowledge_survive(self):
        first = self.engine.synchronize(self.batch)
        self.assertEqual(first["added"], 2)
        self.assertEqual(self.engine.synchronize(self.batch)["status"], "NO_CHANGE")
        manager = KnowledgeManager(self.root, self.builder)
        pid = product_id("fixture-source", "1")
        source_file = self.docpath().read_bytes()
        added = manager.change(pid, text="Fixture reviewed comfort description", actor="fixture-human", review_status="approved")
        manager.change(pid, action="body", text="# manual body\nPreserve unknown facts.", actor="fixture-human")
        self.assertEqual(self.docpath().read_bytes(), source_file)
        doc = read_document(self.docpath())
        doc["Unknown_Field"] = {"nested": [1, False, None]}
        atomic_bytes(self.docpath(), render_document(doc).encode())
        changed = copy.deepcopy(self.batch)
        changed["snapshot_id"] = "fixture-v2"
        changed["products"][0]["name"] = "Changed product name"
        changed["products"][0]["specifications"].append({"specification": "EU 43-45"})
        result = self.engine.synchronize(changed)
        self.assertEqual(result["updated"], 1)
        doc = product_with_manual_knowledge(read_document(self.docpath()), read_manual_knowledge(self.engine.store.current()))
        self.assertEqual(doc["Product_Name"], "Changed product name")
        self.assertIn("manual body", doc.body)
        self.assertEqual(doc["Unknown_Field"]["nested"], [1, False, None])
        self.assertEqual(doc["Knowledge_Entries"][0]["entry_id"], added["entry_id"])
        self.assertEqual(doc["Knowledge_Entries"][0]["review_status"], "approved")

    def test_bulk_human_supplement_publishes_reviewed_fields_and_preserves_source(self):
        self.engine.synchronize(self.batch)
        manager = KnowledgeManager(self.root, self.builder)
        pid, second_id = (product_id("fixture-source", x) for x in ("1", "2"))
        fixture_price = {"Factory_Name": "Fixture factory", "Price": 8, "Currency": "USD", "Unit": "pair",
                         "Price_Term": "EXW", "Verified_At": "2026-11-01"}
        submission = [{"sku": " test-ab12 ", "source_id": "fixture-source", "text": "Reviewed heel cushioning during a sample trial",
                       "attributes": {"Scenario_Tags": ["长时间站立"], "Performance_Attributes": {"Cushioning": 4}},
                       "evidence": "Sample trial and fixture quote A", "offer": fixture_price},
                      {"product_id": second_id, "text": "Fixture product for running",
                       "attributes": {"Scenario_Tags": ["跑步"]}, "evidence": "Fixture design sheet"}]
        report = manager.submit(submission, actor="fixture-human")
        manual = read_manual_knowledge(self.engine.store.current())[pid]
        self.assertEqual(manual["sku"], "TEST-AB12")
        self.assertEqual(manual["source"], {"source_id": "fixture-source", "external_id": "1"})
        self.assertEqual(read_document(self.docpath())["Knowledge_Entries"], [])
        record = load_product_file(self.docpath(), self.engine.store.current())[0]
        self.assertEqual(record["product"]["scenario_tags"], [])
        self.assertIsNone(record["factory_offer"])

        with self.assertRaises(ValueError):
            manager.submit([submission[1], {**submission[0], "attributes": {"Price": 1}}], actor="fixture-human")
        self.assertEqual(self.engine.store.current().name, report["generation_id"])
        approval = [{**item, "action": "approve"} for item in report["changes"]]
        builds = self.builder.call_count
        manager.submit(approval, actor="fixture-human")
        self.assertEqual(self.builder.call_count, builds + 1)
        record = load_product_file(self.docpath(), self.engine.store.current())[0]
        self.assertTrue(condition_match(record, {"field": "Scenario_Tags", "op": "eq", "value": "长时间站立"}))
        self.assertNotIn("history", record["product"]["manual_knowledge"][0])
        self.assertEqual(record["product"]["performance_attributes"], {"Cushioning": 4})
        self.assertEqual(record["factory_offer"]["verification_status"], "approved")
        self.assertEqual(record["factory_offer"]["source_reference"], submission[0]["evidence"])
        self.assertEqual(record["provenance"], {"source_id": "fixture-source", "external_id": "1"})
        self.assertIn("EU 36-42", record["semantic_text"])
        self.assertIn("Reviewed heel cushioning", record["semantic_text"])
        self.assertEqual(read_document(self.docpath())["Factory_Offers"], [])
        changed = copy.deepcopy(self.batch)
        changed["snapshot_id"] = "fixture-v2"
        changed["products"][0]["specifications"][0]["description"] = "Protection for rigid work boots"
        self.engine.synchronize(changed)
        record = load_product_file(self.docpath(), self.engine.store.current())[0]
        self.assertIn("Protection for rigid work boots", record["keywords"])
        self.assertIn("Protection for rigid work boots", record["semantic_text"])
        self.assertEqual(record["product"]["scenario_tags"], ["长时间站立"])
        self.assertEqual(manager.submit(submission, actor="fixture-human", review_status="approved")["status"], "NO_CHANGE")
        manager.change(pid, action="delete", entry_id=report["changes"][0]["entry_id"], actor="fixture-human")
        record = load_product_file(self.docpath(), self.engine.store.current())[0]
        self.assertFalse(record["product"]["manual_knowledge"])
        self.assertFalse(record["product"]["scenario_tags"])
        self.assertIsNone(record["factory_offer"])

    def test_duplicate_sku_requires_source_identity_before_saving(self):
        self.batch["products"][1]["sku"] = self.batch["products"][0]["sku"]
        self.engine.synchronize(self.batch)
        manager = KnowledgeManager(self.root, self.builder)
        current = self.engine.store.current()
        sku = self.batch["products"][0]["sku"]
        self.assertEqual(len(manager.find(sku, "fixture-source")), 2)
        item = {"sku": sku, "source_id": "fixture-source", "text": "Fixture observation"}
        with self.assertRaisesRegex(ValueError, "唯一产品"):
            manager.submit([item], actor="fixture-human")
        self.assertEqual(self.engine.store.current(), current)
        manager.submit([{**item, "external_id": "2"}], actor="fixture-human", review_status="approved")
        records = read_manual_knowledge(self.engine.store.current())
        self.assertEqual(list(records), [product_id("fixture-source", "2")])

    def test_id_anomaly_and_incomplete_source_do_not_publish(self):
        self.engine.synchronize(self.batch)
        active = (self.root / "active.json").read_bytes()
        for mutation in ("duplicate", "incomplete", "wrong_count"):
            bad = copy.deepcopy(self.batch)
            if mutation == "duplicate": bad["products"][1]["external_id"] = "1"
            if mutation == "incomplete": bad["complete"] = False
            if mutation == "wrong_count": bad["total_products"] = 3
            with self.assertRaises(ValueError): self.engine.synchronize(bad)
            self.assertEqual((self.root / "active.json").read_bytes(), active)

    def test_missing_sku_rename_and_disabled_are_not_confused(self):
        self.engine.synchronize(self.batch)
        changed = copy.deepcopy(self.batch)
        changed["products"][0]["sku"] = "renamed"
        changed["products"][1]["disabled_verified"] = True
        result = self.engine.synchronize(changed)
        self.assertTrue(any(c["reason"] == "SKU_RENAMED_REVIEW_REQUIRED" for c in result["conflicts"]))
        self.assertEqual(read_document(self.docpath())["SKU_ID"], "TEST-AB12")
        changed["products"] = changed["products"][:1]
        changed["total_products"] = 1
        self.assertEqual(self.engine.synchronize(changed)["source_missing"], 1)

    def test_image_price_offer_validation_and_failed_index_rollback(self):
        # Explicit fixture bytes and approved fixture provenance; no claim about real CRM price changes.
        data = b"\xff\xd8\xfffixture"
        image = {"base64": base64.b64encode(data).decode(), "format": "jpeg",
                 "sha256": hashlib.sha256(data).hexdigest()}
        self.batch["products"][0]["image"] = image
        first = self.engine.synchronize(self.batch)
        self.assertTrue((self.docpath().parent / read_document(self.docpath())["Main_Image"]).is_file())
        bad = copy.deepcopy(self.batch)
        bad["products"][0]["verified_offers"] = [{"Factory_Name": "Fixture factory", "Price": 8}]
        with self.assertRaises(ValueError): self.engine.synchronize(bad)
        offer = {"Factory_Name": "Fixture factory", "OfferID": "fixture-offer", "Currency": "USD", "Unit": "pair",
            "Verified_At": "2026-01-01", "Source_Reference": "fixture-approved", "Verification_Status": "approved", "Price": 8}
        self.batch["products"][0]["verified_offers"] = [offer]
        self.engine.synchronize(self.batch)
        self.assertEqual(read_document(self.docpath())["Factory_Offers"][0]["Price"], 8)
        self.batch["products"][0]["verified_offers"][0]["Price"] = 9
        self.engine.synchronize(self.batch)
        self.assertEqual(read_document(self.docpath())["Factory_Offers"][0]["Price"], 9)
        active = (self.root / "active.json").read_bytes()
        self.builder.side_effect = RuntimeError("fixture failure")
        self.batch["products"][0]["name"] = "another change"
        with self.assertRaises(RuntimeError): self.engine.synchronize(self.batch)
        self.assertEqual((self.root / "active.json").read_bytes(), active)

    def test_ai_review_edit_delete_history_and_owner_guards(self):
        self.engine.synchronize(self.batch)
        manager = KnowledgeManager(self.root, self.builder)
        pid = product_id("fixture-source", "1")
        with self.assertRaises(ValueError):
            manager.change(pid, text="Unproven claim", actor="ai", origin="ai", review_status="approved")
        result = manager.change(pid, text="Unproven claim", actor="ai", origin="ai")
        entry = result["entry_id"]
        records = load_product_file(self.docpath(), self.engine.store.current())
        self.assertNotIn("Unproven claim", records[0]["semantic_text"])
        manager.change(pid, action="approve", entry_id=entry, actor="fixture-human")
        records = load_product_file(self.docpath(), self.engine.store.current())
        self.assertIn("Unproven claim", records[0]["semantic_text"])
        manager.change(pid, action="edit", entry_id=entry, text="Changed", actor="fixture-human")
        manager.change(pid, action="delete", entry_id=entry, actor="fixture-human")
        doc = product_with_manual_knowledge(read_document(self.docpath()), read_manual_knowledge(self.engine.store.current()))
        self.assertTrue(doc["Knowledge_Entries"][0]["deleted"])
        self.assertEqual(len(doc["Knowledge_Entries"][0]["history"]), 3)
        with self.assertRaises(ValueError):
            manual_guard(doc, {**doc, "Product_Name": "unauthorized overwrite"})


    def test_report_failure_after_publication_does_not_claim_database_rollback(self):
        from unittest.mock import patch
        from data_sources import engine as module
        actual = module.atomic_json
        def write(path, value):
            if Path(path).name == "report.json" and value.get("status") == "PUBLISHED":
                raise OSError("fixture report disk failure")
            return actual(path, value)
        with patch("data_sources.engine.atomic_json", side_effect=write):
            result = self.engine.synchronize(self.batch)
        self.assertEqual(result["status"], "PUBLISHED")
        self.assertTrue(any(w.get("code") == "REPORT_WRITE_FAILED_AFTER_PUBLICATION" for w in result["warnings"]))
        self.engine.store.verify()

    def test_textual_sku_does_not_use_partial_numeric_equality(self):
        self.assertFalse(condition_match({"product_sku": "AB12"}, {"field":"SKU_ID","op":"eq","value":"CD12"}))
        self.assertFalse(condition_match({"factory_offer": None}, {"field":"MOQ","op":"neq","value":10}))
