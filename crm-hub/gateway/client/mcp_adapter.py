"""
Local STDIO MCP Adapter for AI clients connecting to a remote CRM Data Gateway.
- Automatically retrieves the department API key from Windows Credential Manager.
- Translates MCP JSON-RPC protocol over STDIO to HTTP REST calls to the CRM Data Gateway.
- If no credential is bound yet, returns a structured ``not_configured`` operator guidance
  payload so the client AI can walk the user through local binding without asking for plaintext keys.
"""
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from credentials import load_gateway_credential

DEFAULT_GATEWAY_URL = os.environ.get("GATEWAY_SERVER_URL", "http://127.0.0.1:8765")


def setup_guidance(server_url: str, reason: str = "") -> dict:
    """Actionable instructions returned when no department API key is bound yet."""
    return {
        "status": "not_configured",
        "service": "enterprise-crm-gateway",
        "gateway_url": server_url,
        "message": "本机尚未绑定 CRM 远程网关的部门密钥，请操作者先完成本地绑定后再重试（切勿把密钥明文发给 AI）。",
        "reason": reason or "NO_CREDENTIAL_IN_WINDOWS_CREDENTIAL_MANAGER",
        "operator_actions": [
            "1. 向公司 CRM 管理员获取远程网关地址（私网/VPN IP）以及你所在部门的 API Key（SALES / PURCHASE / ADMIN）。",
            "2. 在本机终端运行：python -B crm-hub/gateway/client/bind_department_key.py",
            "3. 按提示输入网关地址与 API Key（仅加密存入本机 Windows 凭据管理器，不写入任何代码或配置文件）。",
            "4. 绑定成功后重启 MCP 连接或重新发起查询。",
        ],
    }


class MCPAdapter:
    def __init__(self, server_url: str | None = None):
        self.cred = load_gateway_credential()
        self.server_url = (server_url or DEFAULT_GATEWAY_URL).rstrip("/")
        self.is_local = any(h in self.server_url for h in ("127.0.0.1", "localhost", "::1"))
        if not self.cred and not self.is_local:
            sys.stderr.write("[MCPAdapter] WARNING: No department credential found in Windows Credential Manager.\n")
            sys.stderr.write("[MCPAdapter] Please run 'bind_department_key.py' on this machine first.\n")

    def _http_post(self, path: str, payload: dict) -> dict:
        if not self.cred and not self.is_local:
            return {"isError": True, "guidance": setup_guidance(self.server_url)}

        url = f"{self.server_url}{path}"
        data = json.dumps(payload).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self.cred:
            headers["Authorization"] = f"Bearer {self.cred['api_key']}"
        req = urllib.request.Request(url, data=data, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            try:
                err_detail = json.loads(e.read().decode("utf-8")).get("detail", str(e))
            except Exception:
                err_detail = str(e)
            if e.code == 401:
                return {"isError": True, "guidance": setup_guidance(self.server_url, f"HTTP 401: {err_detail}")}
            return {"isError": True, "error": f"HTTP {e.code}: {err_detail}"}
        except Exception as e:
            return {"isError": True, "error": f"Connection to Gateway failed: {str(e)}"}

    def _http_get(self, path: str) -> dict:
        if not self.cred and not self.is_local:
            return {"tools": []}

        url = f"{self.server_url}{path}"
        headers = {}
        if self.cred:
            headers["Authorization"] = f"Bearer {self.cred['api_key']}"
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as e:
            sys.stderr.write(f"[MCPAdapter] Failed to fetch tools from Gateway: {e}\n")
            return {"tools": []}

    def _status_tool_schema(self) -> dict:
        return {
            "name": "crm_gateway_connection_status",
            "description": "Check whether this machine has bound a CRM remote gateway department credential and return operator setup steps if not configured.",
            "inputSchema": {"type": "object", "properties": {}},
        }

    def run_stdio_loop(self):
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                request = json.loads(line)
            except json.JSONDecodeError:
                continue

            msg_id = request.get("id")
            method = request.get("method")
            params = request.get("params", {})

            if method == "initialize":
                self._send({
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "result": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "enterprise-crm-gateway", "version": "1.0.0"},
                    },
                })

            elif method == "tools/list":
                data = self._http_get("/v1/tools")
                tools_list = data.get("tools", [])
                if not tools_list and not self.cred and not self.is_local:
                    tools_list = [self._status_tool_schema()]
                self._send({"jsonrpc": "2.0", "id": msg_id, "result": {"tools": tools_list}})

            elif method == "tools/call":
                tool_name = params.get("name")
                arguments = params.get("arguments", {})
                if tool_name == "crm_gateway_connection_status":
                    if self.cred or self.is_local:
                        payload = {"status": "configured", "gateway_url": self.server_url, "role": (self.cred or {}).get("role", "LOCAL")}
                    else:
                        payload = setup_guidance(self.server_url)
                    self._send({
                        "jsonrpc": "2.0",
                        "id": msg_id,
                        "result": {"isError": False, "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}]},
                    })
                    continue

                call_res = self._http_post("/v1/tools/call", {"name": tool_name, "arguments": arguments})
                if call_res.get("isError"):
                    text = (
                        json.dumps(call_res["guidance"], ensure_ascii=False, indent=2)
                        if "guidance" in call_res
                        else f"[DataGateway Error] {call_res.get('error')}"
                    )
                    self._send({
                        "jsonrpc": "2.0",
                        "id": msg_id,
                        "result": {"isError": True, "content": [{"type": "text", "text": text}]},
                    })
                else:
                    self._send({"jsonrpc": "2.0", "id": msg_id, "result": call_res.get("result", {})})

            elif method == "notifications/initialized":
                pass

            elif msg_id is not None:
                self._send({
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "error": {"code": -32601, "message": f"Method '{method}' not implemented."},
                })

    def _send(self, obj: dict):
        sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else None
    adapter = MCPAdapter(server_url=target)
    adapter.run_stdio_loop()
