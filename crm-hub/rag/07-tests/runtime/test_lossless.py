"""Regression: preserve every field and Markdown through legacy maintenance."""
import copy
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "03-data-management/runtime")]
from knowledge_document import ProductDocument, read_document, render_document, export_document, field_diff
from maintenance import _merge_candidate, build_plan, commit_plan
from common import dump_product_md


def product():
    return ProductDocument({
        "Product_Category": "示例品类", "SKU_ID": "LOSSLESS-TEST", "Main_Image": "main.jpg",
        "Unknown": {"nested": [1, False, None, {"description": "manual --- text"}]},
        "Manual_Selling_Points": ["审核过的说明"],
        "Performance_Attributes": {"Cushioning": 3, "Extra_Attribute": {"raw": 0}},
        "Extended_Knowledge": {"status": "pending", "text": "unverified claim"},
        "Factory_Offers": [{"Factory_Name": "Fixture Factory", "Price": 1.5,
                            "Unknown_Offer_Field": {"note": "retain"}}]
    }, "# 手工正文\r\n\r\n卖点，不是自动生成事实。\r\n---\r\n")


class LosslessTests(unittest.TestCase):
    def test_read_modify_save_reload_export_preserves_every_field_and_body(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "product.md"
            original = product()
            path.write_bytes(render_document(original).encode())
            loaded = read_document(path)
            before = export_document(path)
            merged, changes = _merge_candidate(loaded, {"SKU_ID": original["SKU_ID"],
                "Factory_Offers": [{"Factory_Name": "Fixture Factory", "Price": 2.5}]})
            expected = copy.deepcopy(original)
            expected["Factory_Offers"][0]["Price"] = 2.5
            path.write_bytes(dump_product_md(merged).encode())
            again = read_document(path)
            self.assertEqual(dict(again), dict(expected))
            self.assertEqual(again.body, original.body)
            self.assertEqual(export_document(path)["body"], before["body"])
            self.assertEqual(len(field_diff(original, again)), 1)

    def test_duplicate_yaml_is_rejected_instead_of_lost(self):
        from knowledge_document import parse_text
        with self.assertRaises(ValueError):
            parse_text("---\nSKU_ID: one\nSKU_ID: two\n---\nbody")

    def test_failed_commit_restores_exact_original_and_rejects_stale_plan(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"PRODUCT_DATA_ROOT": folder}):
            root = Path(folder)
            from common import category_dir
            path = root / "Product_KB" / category_dir("示例品类") / "LOSSLESS-TEST" / "product.md"
            path.parent.mkdir(parents=True)
            path.write_bytes(render_document(product()).encode())
            original = path.read_bytes()
            candidate = {"products": [{"Product_Category": "示例品类", "SKU_ID": "LOSSLESS-TEST",
                "Factory_Offers": [{"Factory_Name": "Fixture Factory", "Price": 2.5}]}]}
            plan = build_plan(candidate)
            with patch("maintenance.write_json", side_effect=OSError("injected report failure")):
                with self.assertRaises(OSError):
                    commit_plan(plan)
            self.assertEqual(path.read_bytes(), original)
            plan = build_plan(candidate)
            path.write_bytes(original + b"edited")
            with self.assertRaises(RuntimeError):
                commit_plan(plan)
            self.assertEqual(path.read_bytes(), original + b"edited")
