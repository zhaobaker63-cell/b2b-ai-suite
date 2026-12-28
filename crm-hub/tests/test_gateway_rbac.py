"""Unit tests for CRM gateway RBAC (aligned with all 26 schema tools), auth, and client guidance."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

_TMP = tempfile.TemporaryDirectory()
os.environ["GATEWAY_KEYS_STORE"] = str(Path(_TMP.name) / "keys.json")
os.environ["GATEWAY_AUDIT_DB"] = str(Path(_TMP.name) / "audit.db")
os.environ["GATEWAY_HMAC_SALT"] = "test-unit-salt-not-for-prod"

HUB_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HUB_ROOT / "gateway" / "server"))
sys.path.insert(0, str(HUB_ROOT / "gateway" / "client"))

from starlette.testclient import TestClient
import gateway_server
import mcp_adapter
from rbac import ADMIN_ONLY_TOOLS, ROLE_PERMISSIONS, is_tool_allowed


class TestGatewayRBAC(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _, cls.admin_key = gateway_server.key_manager.generate_key("ADMIN", "test")
        _, cls.sales_key = gateway_server.key_manager.generate_key("SALES", "test")
        _, cls.purchase_key = gateway_server.key_manager.generate_key("PURCHASE", "test")
        cls.client = TestClient(gateway_server.app)

    @classmethod
    def tearDownClass(cls):
        _TMP.cleanup()

    def test_all_schema_tools_registered_in_admin_rbac(self):
        crm_schema = json.loads((HUB_ROOT / "config" / "crm_mcp_schema.json").read_text(encoding="utf-8"))
        rag_schema = json.loads((HUB_ROOT / "config" / "rag_mcp_schema.json").read_text(encoding="utf-8"))
        schema_names = {t["name"] for t in crm_schema + rag_schema}
        self.assertEqual(len(schema_names), 26)
        self.assertEqual(schema_names, ROLE_PERMISSIONS["ADMIN"])

    def test_health_and_unauth(self):
        self.assertEqual(self.client.get("/health").status_code, 200)
        self.assertEqual(self.client.get("/v1/tools").status_code, 401)

    def test_role_tool_list_counts(self):
        r_admin = self.client.get("/v1/tools", headers={"Authorization": f"Bearer {self.admin_key}"})
        r_sales = self.client.get("/v1/tools", headers={"Authorization": f"Bearer {self.sales_key}"})
        r_purch = self.client.get("/v1/tools", headers={"Authorization": f"Bearer {self.purchase_key}"})
        self.assertEqual(len(r_admin.json()["tools"]), 26)
        sales_names = {t["name"] for t in r_sales.json()["tools"]}
        purch_names = {t["name"] for t in r_purch.json()["tools"]}
        self.assertFalse(sales_names & ADMIN_ONLY_TOOLS)
        self.assertFalse(purch_names & ADMIN_ONLY_TOOLS)
        self.assertNotIn("get_purchase_orders", sales_names)
        self.assertNotIn("get_quote_details", purch_names)
        self.assertIn("search_products", sales_names)
        self.assertIn("search_products", purch_names)

    def test_no_mail_tools_in_any_role(self):
        for role, tools in ROLE_PERMISSIONS.items():
            self.assertEqual([t for t in tools if t.startswith("mail_")], [], role)

    def test_mail_call_explicitly_rejected(self):
        for key in (self.admin_key, self.sales_key, self.purchase_key):
            resp = self.client.post(
                "/v1/tools/call",
                headers={"Authorization": f"Bearer {key}"},
                json={"name": "mail_search", "arguments": {"query": "test"}},
            )
            self.assertEqual(resp.status_code, 403)
            self.assertIn("local-info-hub", resp.json()["detail"])

    def test_dynamic_and_history_field_isolation(self):
        self.assertFalse(is_tool_allowed("SALES", "get_purchase_orders")[0])
        self.assertFalse(is_tool_allowed("SALES", "run_dynamic_analysis", {"request": {"metrics": ["factory_price"]}})[0])
        self.assertFalse(is_tool_allowed("SALES", "query_business_history", {"domain": "purchase"})[0])
        self.assertTrue(is_tool_allowed("SALES", "query_business_history", {"domain": "purchase", "released_only": True})[0])
        self.assertFalse(is_tool_allowed("PURCHASE", "get_quote_details")[0])
        self.assertFalse(is_tool_allowed("PURCHASE", "run_dynamic_analysis", {"request": {"metrics": ["sales_amount"]}})[0])
        self.assertFalse(is_tool_allowed("PURCHASE", "query_business_history", {"domain": "quotation"})[0])

    def test_admin_can_read_audit(self):
        self.assertEqual(self.client.get("/v1/audit/recent", headers={"Authorization": f"Bearer {self.admin_key}"}).status_code, 200)
        self.assertEqual(self.client.get("/v1/audit/recent", headers={"Authorization": f"Bearer {self.sales_key}"}).status_code, 403)

    def test_client_adapter_unconfigured_returns_guidance(self):
        with patch.object(mcp_adapter, "load_gateway_credential", return_value=None):
            adapter = mcp_adapter.MCPAdapter("http://10.0.0.10:8765")
            res = adapter._http_post("/v1/tools/call", {"name": "find_customer", "arguments": {}})
            self.assertTrue(res["isError"])
            self.assertEqual(res["guidance"]["status"], "not_configured")
            self.assertTrue(len(res["guidance"]["operator_actions"]) >= 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
