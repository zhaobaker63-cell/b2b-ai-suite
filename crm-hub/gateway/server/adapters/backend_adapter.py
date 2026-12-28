"""
Backend Adapter: connects to the CRM core MCP server and Product RAG MCP server via the MCP Python SDK.
All paths are resolved via environment variables or repository-relative defaults (no hardcoded drive letters).
"""
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

HUB_ROOT = Path(os.environ.get("CRM_HUB_ROOT", Path(__file__).resolve().parents[3])).resolve()
CRM_PYTHON = os.environ.get("CRM_PYTHON", sys.executable)
CRM_ENTRY = os.environ.get("CRM_MCP_ENTRY", str(HUB_ROOT / "core" / "mcp_server.py"))
RAG_ENTRY = os.environ.get("RAG_MCP_ENTRY", str(HUB_ROOT / "rag" / "05-retrieval-tool" / "runtime" / "mcp_server.py"))
CRM_SCHEMA_PATH = Path(os.environ.get("CRM_SCHEMA_PATH", HUB_ROOT / "config" / "crm_mcp_schema.json"))
RAG_SCHEMA_PATH = Path(os.environ.get("RAG_SCHEMA_PATH", HUB_ROOT / "config" / "rag_mcp_schema.json"))


class BackendAdapter:
    def __init__(self):
        self._tool_cache: List[Dict[str, Any]] = []
        self._tool_routing: Dict[str, str] = {}
        self._load_schemas()

    def _load_schemas(self):
        if CRM_SCHEMA_PATH.is_file():
            try:
                crm_tools = json.loads(CRM_SCHEMA_PATH.read_text(encoding="utf-8"))
                for t in crm_tools:
                    name = t.get("name")
                    if name:
                        self._tool_cache.append(t)
                        self._tool_routing[name] = "CRM"
            except Exception as exc:
                print(f"[Adapter] Warning: failed to load CRM schema {CRM_SCHEMA_PATH}: {exc}")

        if RAG_SCHEMA_PATH.is_file():
            try:
                rag_tools = json.loads(RAG_SCHEMA_PATH.read_text(encoding="utf-8"))
                for t in rag_tools:
                    name = t.get("name")
                    if name:
                        self._tool_cache.append(t)
                        self._tool_routing[name] = "RAG"
            except Exception as exc:
                print(f"[Adapter] Warning: failed to load RAG schema {RAG_SCHEMA_PATH}: {exc}")

    def get_all_tools(self) -> List[Dict[str, Any]]:
        return self._tool_cache

    def resolve_source(self, tool_name: str) -> str:
        return self._tool_routing.get(tool_name, "RAG" if tool_name.startswith("product_kb_") else "CRM")

    async def invoke_tool(self, tool_name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        source = self.resolve_source(tool_name)
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"

        entry = RAG_ENTRY if source == "RAG" else CRM_ENTRY
        params = StdioServerParameters(command=CRM_PYTHON, args=["-B", entry], env=env)
        try:
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    result = await session.call_tool(tool_name, arguments=arguments or {})
                    contents = []
                    for c in getattr(result, "content", []):
                        item = {"type": getattr(c, "type", "text")}
                        if hasattr(c, "text"):
                            item["text"] = c.text
                        elif hasattr(c, "data"):
                            item["data"] = c.data
                            item["mimeType"] = getattr(c, "mimeType", "application/octet-stream")
                        contents.append(item)
                    return {
                        "isError": bool(getattr(result, "isError", False)),
                        "content": contents,
                    }
        except Exception as exc:
            return {
                "isError": True,
                "content": [{"type": "text", "text": f"[BackendAdapter Error] {source} tool '{tool_name}' failed: {exc}"}],
            }
