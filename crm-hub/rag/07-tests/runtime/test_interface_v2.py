"""The Agent receives the actual Search_Request contract during tool discovery."""
import importlib.util
import sys
import unittest
from pathlib import Path
REPO = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(REPO), str(REPO / "05-retrieval-tool/runtime")]
from request_schema import SearchRequest
from pydantic import ValidationError


class InterfaceSchemaTests(unittest.TestCase):
    def test_free_text_has_named_property_and_unknown_aliases_are_rejected(self):
        schema = SearchRequest.model_json_schema()
        self.assertIn("semantic_query", schema["properties"])
        self.assertFalse(schema["additionalProperties"])
        self.assertIn("hard_conditions", schema["properties"])
        with self.assertRaises(ValidationError):
            SearchRequest(query="guessing a non-existent field")

    def test_nested_conditions_and_limits_are_bounded(self):
        with self.assertRaises(ValidationError):
            SearchRequest(hard_conditions=[{"field":"SKU_ID","op":"arbitrary","value":"test"}])
        with self.assertRaises(ValidationError):
            SearchRequest(semantic_query="x"*4001)
