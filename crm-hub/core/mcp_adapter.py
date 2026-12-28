"""Thin stdio transport. Planning and business interpretation remain with the Agent."""
import asyncio
import inspect
import json
import logging
import os
import sys
import threading
import time
from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from data_service import DataService, TASK_ID

_last_activity = time.time()
_active_calls = 0
_calls_lock = threading.Lock()
_watchdog_started = False


def _start_idle_watchdog():
    """Bound the reader's lifetime when the MCP client session ends without
    closing the pipe (observed: orphaned reader chains outlive their session).
    Task pins persist in the snapshot catalog, so an idle exit is lossless;
    the client re-spawns the reader on the next call. Set CRM_IDLE_EXIT=0 to
    disable. Read-only state only is dropped."""
    global _watchdog_started
    idle_exit = int(os.environ.get("CRM_IDLE_EXIT", "600"))
    if idle_exit <= 0 or _watchdog_started:
        return
    _watchdog_started = True

    def loop():
        while True:
            time.sleep(15)
            with _calls_lock:
                busy = _active_calls > 0
            if not busy and (time.time() - _last_activity > idle_exit):
                print("CRM reader exiting after %ss idle; client will re-spawn on demand." % idle_exit,
                      file=sys.stderr, flush=True)
                os._exit(0)

    threading.Thread(target=loop, name="crm-idle-watchdog", daemon=True).start()


class EvidenceMCP(FastMCP):
    def __init__(self, service):
        self.data_service = service
        # SDK warnings for unknown names can echo untrusted request text.
        logging.getLogger("mcp.server.lowlevel.server").setLevel(logging.ERROR)
        super().__init__("CRM AI Bridge V1.0", log_level="WARNING", instructions=(
            "Use reviewed tools only. Results carry snapshot/rule/mapping evidence. "
            "Reuse task_id across a task; default calls on one stdio session pin one snapshot. "
            "Use query_business_history for document facts. Use describe_dynamic_analysis then run_dynamic_analysis for ad-hoc grouped analysis; "
            "the dynamic tool accepts reviewed dimensions and metrics only, never SQL or Python. "
            "Pass verified product.rag_source identity to Product RAG. Check unresolved counts and coverage before asserting purchase absence. "
            "Do not mix currencies or quantity units, assume unknown joins, or infer revenue from contract totals."))

    async def call_tool(self, name, arguments):
        global _last_activity, _active_calls
        with _calls_lock:
            _active_calls += 1
            _last_activity = time.time()
        try:
            args = dict(arguments or {}) if isinstance(arguments, (dict, type(None))) else arguments
            task_id = args.pop("task_id", None) if isinstance(args, dict) else None
            result = await asyncio.to_thread(self.data_service.execute, name, args, task_id)
            message = result
            if name == "query_business_history":
                # Keep the structured result compatible and emit one copy of the rows in text.
                history = result.get("data") or {}
                message = {key: value for key, value in result.items() if key not in history or key == "status"}
            return CallToolResult(content=[TextContent(type="text", text=json.dumps(message, ensure_ascii=False))],
                                  structuredContent=result, isError=bool(result["errors"]))
        finally:
            with _calls_lock:
                _active_calls = max(0, _active_calls - 1)
                _last_activity = time.time()


def build_server(service=None):
    service = service or DataService()
    app = EvidenceMCP(service)
    _start_idle_watchdog()
    annotations = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
    for name, handler in service.functions.items():
        def make(tool, function):
            def invoke(**args) -> dict:
                return service.execute(tool, args, args.pop("task_id", None))
            signature = inspect.signature(function)
            params = list(signature.parameters.values())
            params.append(inspect.Parameter("task_id", inspect.Parameter.KEYWORD_ONLY,
                                           default=None, annotation=TASK_ID))
            invoke.__signature__ = signature.replace(parameters=params, return_annotation=dict)
            invoke.__name__ = tool
            invoke.__doc__ = (function.__doc__ or "Reviewed local query") + " 返回统一数据凭证；task_id 可固定跨调用版本。"
            return invoke
        app.tool(name=name, annotations=annotations)(make(name, handler))
    return app
