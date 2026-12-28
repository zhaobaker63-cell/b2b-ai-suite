"""
Local STDIO MCP Adapter for Accio.
Runs as a child process of Accio.
- Automatically retrieves department API key from Windows Credential Manager.
- Translates MCP JSON-RPC protocol over STDIO to HTTP REST calls to CRM Data Gateway.
- Zero plaintext on disk or in commandline arguments.
"""
import json
import sys
import os
import urllib.request
import urllib.error
from pathlib import Path

# Include current directory for credentials.py
sys.path.insert(0, str(Path(__file__).resolve().parent))
from credentials import load_gateway_credential

DEFAULT_GATEWAY_URL = os.environ.get("GATEWAY_SERVER_URL", "http://127.0.0.1:8765")


class MCPAdapter:
    def __init__(self, server_url: str | None = None):
        self.cred = load_gateway_credential()
        self.server_url = (server_url or DEFAULT_GATEWAY_URL).rstrip("/")
        self.is_local = any(h in self.server_url for h in ("127.0.0.1", "localhost", "::1"))
        if not self.cred and not self.is_local:
            # Output warning to stderr, which Accio logs without breaking STDIO JSON-RPC
            sys.stderr.write("[MCPAdapter] WARNING: No department credential found in Windows Credential Manager.\n")
            sys.stderr.write("[MCPAdapter] Please run 'bind_department_key.py' on this machine first.\n")

    def _http_post(self, path: str, payload: dict) -> dict:
        if not self.cred and not self.is_local:
            return {"isError": True, "error": "CLIENT_UNAUTHENTICATED: No credential bound in Windows Credential Manager."}

        url = f"{self.server_url}{path}"
        data = json.dumps(payload).encode("utf-8")
        headers = {
            "Content-Type": "application/json"
        }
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

    def run_stdio_loop(self):
        """Standard MCP JSON-RPC 2.0 loop reading from stdin and writing to stdout."""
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
                response = {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "result": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {
                            "tools": {}
                        },
                        "serverInfo": {
                            "name": "enterprise-data-gateway",
                            "version": "0.1.0"
                        }
                    }
                }
                self._send(response)

            elif method == "tools/list":
                data = self._http_get("/v1/tools")
                tools_list = data.get("tools", [])
                response = {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "result": {
                        "tools": tools_list
                    }
                }
                self._send(response)

            elif method == "tools/call":
                tool_name = params.get("name")
                arguments = params.get("arguments", {})
                call_res = self._http_post("/v1/tools/call", {"name": tool_name, "arguments": arguments})

                if call_res.get("isError"):
                    response = {
                        "jsonrpc": "2.0",
                        "id": msg_id,
                        "result": {
                            "isError": True,
                            "content": [
                                {
                                    "type": "text",
                                    "text": f"[DataGateway Error] {call_res.get('error')}"
                                }
                            ]
                        }
                    }
                else:
                    inner_res = call_res.get("result", {})
                    response = {
                        "jsonrpc": "2.0",
                        "id": msg_id,
                        "result": inner_res
                    }
                self._send(response)

            elif method == "notifications/initialized":
                # Client notification, no reply needed
                pass

            else:
                if msg_id is not None:
                    response = {
                        "jsonrpc": "2.0",
                        "id": msg_id,
                        "error": {
                            "code": -32601,
                            "message": f"Method '{method}' not implemented."
                        }
                    }
                    self._send(response)

    def _send(self, obj: dict):
        line = json.dumps(obj, ensure_ascii=False)
        sys.stdout.write(line + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else None
    adapter = MCPAdapter(server_url=target)
    adapter.run_stdio_loop()
