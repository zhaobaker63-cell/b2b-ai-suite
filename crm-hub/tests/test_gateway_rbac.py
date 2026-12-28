"""Unit tests for CRM gateway RBAC, auth, and exclusion of personal mail_* tools."""
import os
import sys
import tempfile
import unittest
from pathlib import Path

_TMP = tempfile.TemporaryDirectory()
os.environ["GATEWAY_KEYS_STORE"] = str(Path(_TMP.name) / "keys.json")
os.environ["GATEWAY_AUDIT_DB"] = str(Path(_TMP.name) / "audit.db")
os.environ["GATEWAY_HMAC_SALT"] = "test-unit-salt-not-for-prod"

GW_SERVER = Path(__file__).resolve().parent.parent / "gateway" / "server"
sys.path.insert(0, str(GW_SERVER))

from starlette.testclient import TestClient
import gateway_server
from rbac import ROLE_PERMISSIONS, is_tool_allowed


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

    def test_health(self):
        resp = self.client.get("/health")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["status"], "ok")

    def test_unauthenticated_blocked(self):
        resp = self.client.get("/v1/tools")
        self.assertEqual(resp.status_code, 401)

    def test_no_mail_tools_in_any_role(self):
        for role, tools in ROLE_PERMISSIONS.items():
            mail_tools = [t for t in tools if t.startswith("mail_")]
            self.assertEqual(mail_tools, [], f"{role} should not include mail_* tools")

    def test_mail_call_explicitly_rejected(self):
        for key in (self.admin_key, self.sales_key, self.purchase_key):
            resp = self.client.post(
                "/v1/tools/call",
                headers={"Authorization": f"Bearer {key}"},
                json={"name": "mail_search", "arguments": {"query": "test"}},
            )
            self.assertEqual(resp.status_code, 403)
            self.assertIn("local-info-hub", resp.json()["detail"])

    def test_sales_blocked_from_procurement_tools(self):
        ok, _ = is_tool_allowed("SALES", "get_purchase_orders")
        self.assertFalse(ok)
        ok, _ = is_tool_allowed("SALES", "run_dynamic_analysis", {"request": {"metrics": ["factory_price"]}})
        self.assertFalse(ok)

    def test_purchase_blocked_from_sales_margin_tools(self):
        ok, _ = is_tool_allowed("PURCHASE", "get_quote_details")
        self.assertFalse(ok)
        ok, _ = is_tool_allowed("PURCHASE", "run_dynamic_analysis", {"request": {"metrics": ["sales_amount"]}})
        self.assertFalse(ok)

    def test_admin_can_read_audit(self):
        resp = self.client.get("/v1/audit/recent", headers={"Authorization": f"Bearer {self.admin_key}"})
        self.assertEqual(resp.status_code, 200)
        resp_sales = self.client.get("/v1/audit/recent", headers={"Authorization": f"Bearer {self.sales_key}"})
        self.assertEqual(resp_sales.status_code, 403)


if __name__ == "__main__":
    unittest.main(verbosity=2)
