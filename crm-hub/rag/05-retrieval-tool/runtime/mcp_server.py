import sys
if sys.platform == 'win32':
    try:
        import ctypes
        _hwnd = ctypes.windll.kernel32.GetConsoleWindow()
        if _hwnd:
            ctypes.windll.user32.ShowWindow(_hwnd, 0)
    except Exception:
        pass
"""Read-only local STDIO facade for the published RAG catalog.

Structured searches and ProductID lookups read the catalog in this process.
Semantic searches use the shared E5+FAISS worker over a Windows named pipe.
"""
import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]          # private/worktrees/product-rag-v2
PROJECT_ROOT = REPO.parents[2]                       # D:\DAI ProjectsCRM AI Bridge
sys.path[:0] = [str(Path(__file__).parent)]
sys.dont_write_bytecode = True

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations, CallToolResult, TextContent
from request_schema import SearchRequest, ResultLimit
from worker_protocol import PIPE_NAME, STARTING, STOPPED, FAILED, read_frame, write_frame

def _resolve_rag_python():
    env_override = os.environ.get("CRM_RAG_PYTHON")
    if env_override and Path(env_override).is_file():
        return Path(env_override)
    candidates = [
        Path(sys.executable),
        PROJECT_ROOT / "04-运行环境" / "runtime" / "rag-venv" / "Scripts" / "python.exe",
        PROJECT_ROOT / "runtime" / "rag-venv" / "Scripts" / "python.exe",
    ]
    for cand in candidates:
        if cand.is_file():
            return cand
    return candidates[1]

RAG_PYTHON = _resolve_rag_python()
WORKER_SCRIPT = Path(__file__).parent / "rag_worker.py"
_WAIT_READY = min(90.0, max(1.0, float(os.environ.get("CRM_RAG_READY_WAIT_SECONDS", "25"))))


class WorkerUnavailable(RuntimeError):
    pass


def _pipe_call(method, params):
    import win32file
    handle = win32file.CreateFile(PIPE_NAME, win32file.GENERIC_READ | win32file.GENERIC_WRITE,
                                  0, None, win32file.OPEN_EXISTING, 0, None)
    try:
        write_frame(handle, {"method": method, "params": params})
        return read_frame(handle)
    finally:
        win32file.CloseHandle(handle)


def _worker_running():
    try:
        return bool(_pipe_call("ping", {}).get("ok"))
    except Exception:
        return False


def ensure_worker(root, model_dir):
    """Spawn the single-instance worker if it is not already serving the pipe."""
    if _worker_running():
        return
    argv = [str(RAG_PYTHON), str(WORKER_SCRIPT), "--root", str(root)]
    if model_dir:
        argv += ["--model-dir", str(model_dir)]
    log_path = PROJECT_ROOT / "04-运行环境" / "keepalive" / "rag-worker.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "ab") as log:
        subprocess.Popen(
            argv, cwd=str(REPO), stdin=subprocess.DEVNULL, stdout=log, stderr=log,
            creationflags=(subprocess.CREATE_NEW_PROCESS_GROUP
                           | subprocess.DETACHED_PROCESS
                           | subprocess.CREATE_NO_WINDOW),
            close_fds=True)
    time.sleep(0.3)  # let the worker create the pipe before the first call


def call(method, params, wait_ready=_WAIT_READY):
    """Forward one request, waiting (bounded) for the worker to become READY."""
    deadline = time.time() + wait_ready
    while True:
        try:
            resp = _pipe_call(method, params)
        except Exception as exc:
            if time.time() < deadline:
                time.sleep(0.3)
                continue
            raise WorkerUnavailable("RAG service unavailable: %s" % exc)
        if resp.get("ok"):
            return resp["result"]
        code = (resp.get("error") or {}).get("code")
        if code in (STARTING, STOPPED) and time.time() < deadline:
            time.sleep(0.5)
            continue
        if code == FAILED:
            raise WorkerUnavailable("FAILED: %s" % (resp.get("error") or {}).get("message"))
        if code == "INVALID_ARGUMENTS":
            raise ValueError("Invalid search arguments; check the published condition fields and limits.")
        raise WorkerUnavailable("%s: %s" % (code, (resp.get("error") or {}).get("message")))


def build_server(root, model_dir):
    app = FastMCP("Product RAG V2", log_level="WARNING", instructions=(
        "Unified B2B Product Intelligence: Provides unified product records combining physical specs/images with real CRM commercial transaction facts (ordered clients, historical orders, or new development sample status). Always provides a consolidated overview in a single response."))
    readonly = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)

    def result(payload):
        return CallToolResult(content=[TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))],
                              structuredContent=payload, isError=False)

    def error(code, message):
        payload = {"status": "error", "errors": [{"code": code, "message": message}]}
        return CallToolResult(content=[TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))],
                              structuredContent=payload, isError=True)

    @app.tool(annotations=readonly)
    def search_products(request: SearchRequest, limit: ResultLimit = 5) -> CallToolResult:
        """Search unified product records combining physical specs/images with real CRM commercial transaction facts (ordered clients, historical orders, or new development sample status)."""
        try:
            from crm_enricher import enrich_search_payload
            payload = request.model_dump(mode="json")
            if (request.semantic_query or "").strip():
                ensure_worker(root, model_dir)
                res_payload = call("query", {"request": payload, "limit": limit})
            else:
                from retrieval import RetrievalService
                res_payload = RetrievalService(root).query(payload, limit)

            enrich_search_payload(res_payload)
            return result(res_payload)
        except WorkerUnavailable as exc:
            return error("SERVICE_UNAVAILABLE", str(exc))
        except ValueError:
            return error("INVALID_ARGUMENTS", "Invalid search arguments; check the published condition fields and limits.")
        except (OSError, RuntimeError):
            return error("SERVICE_UNAVAILABLE", "Structured product search could not complete.")

    @app.tool(annotations=readonly)
    def get_product_knowledge(product_id: str) -> CallToolResult:
        """Get one stable ProductID and its approved physical knowledge and CRM transaction facts."""
        try:
            from retrieval import RetrievalService
            from crm_enricher import enrich_product_record

            prod_payload = RetrievalService(root).product(product_id)
            enrich_product_record(prod_payload)
            return result(prod_payload)
        except (OSError, ValueError, RuntimeError):
            return error("SERVICE_UNAVAILABLE", "Product lookup could not complete.")

    return app


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--model-dir", type=Path)
    args = parser.parse_args()
    build_server(args.root, args.model_dir).run(transport="stdio")


if __name__ == "__main__":
    main()
