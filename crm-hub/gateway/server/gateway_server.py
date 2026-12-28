"""
Standard ASGI Microservice for Enterprise CRM AI Data Gateway.
All operational knobs (host, port, media directories, auth toggles) are driven by environment variables.
"""
import json
import os
import sys
import time
from pathlib import Path

from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
import uvicorn

sys.path.insert(0, str(Path(__file__).resolve().parent))
from audit_logger import AuditLogger
from auth import KeyManager
from rbac import filter_tool_list, is_tool_allowed
from adapters.backend_adapter import BackendAdapter

ALLOW_LOOPBACK_ADMIN = os.environ.get("GATEWAY_ALLOW_LOOPBACK_ADMIN", "false").lower() == "true"
MEDIA_REQUIRE_AUTH = os.environ.get("GATEWAY_MEDIA_REQUIRE_AUTH", "true").lower() == "true"

key_manager = KeyManager()
audit_logger = AuditLogger()
backend_adapter = BackendAdapter()


def extract_bearer_token(request: Request) -> str | None:
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        return auth_header[7:].strip()
    return None


def _resolve_role(request: Request) -> tuple[bool, str | None, str | None]:
    token = extract_bearer_token(request)
    client_ip = request.client.host if request.client else "unknown"
    if not token:
        if ALLOW_LOOPBACK_ADMIN and client_ip in ("127.0.0.1", "::1", "localhost"):
            return True, "ADMIN", None
        return False, None, "MISSING_TOKEN"
    return key_manager.verify_key(token)


class MediaAuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        if MEDIA_REQUIRE_AUTH and any(
            request.url.path.startswith(prefix)
            for prefix in ("/media", "/static/Product_KB", "/Product_KB")
        ):
            ok, _role, err = _resolve_role(request)
            if not ok:
                return JSONResponse({"error": "UNAUTHORIZED", "detail": err}, status_code=401)
        return await call_next(request)


async def health(request: Request):
    return JSONResponse({"status": "ok", "service": "enterprise-crm-ai-gateway", "version": "1.0.0"})


async def list_tools(request: Request):
    t0 = time.time()
    client_ip = request.client.host if request.client else "unknown"
    valid, role, err = _resolve_role(request)
    if not valid or not role:
        audit_logger.log(client_ip, role, "tools/list", {}, False, 401, err or "UNAUTHORIZED", (time.time() - t0) * 1000)
        return JSONResponse({"error": "UNAUTHORIZED", "detail": err}, status_code=401)

    allowed_tools = filter_tool_list(role, backend_adapter.get_all_tools())
    audit_logger.log(client_ip, role, "tools/list", {}, True, 200, f"RETURNED_{len(allowed_tools)}_TOOLS", (time.time() - t0) * 1000)
    return JSONResponse({"role": role, "tools": allowed_tools})


async def call_tool(request: Request):
    t0 = time.time()
    client_ip = request.client.host if request.client else "unknown"
    valid, role, err = _resolve_role(request)
    if not valid or not role:
        audit_logger.log(client_ip, role, "tools/call", {}, False, 401, err or "UNAUTHORIZED", (time.time() - t0) * 1000)
        return JSONResponse({"error": "UNAUTHORIZED", "detail": err}, status_code=401)

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "INVALID_JSON"}, status_code=400)

    tool_name = body.get("name")
    arguments = body.get("arguments") or {}
    if not tool_name:
        return JSONResponse({"error": "MISSING_TOOL_NAME"}, status_code=400)

    allowed, reason = is_tool_allowed(role, tool_name, arguments)
    if not allowed:
        audit_logger.log(client_ip, role, tool_name, arguments, False, 403, reason, (time.time() - t0) * 1000)
        return JSONResponse({"isError": True, "detail": reason}, status_code=403)

    result = await backend_adapter.invoke_tool(tool_name, arguments)
    is_err = bool(result.get("isError", False))
    status = 500 if is_err else 200
    audit_logger.log(client_ip, role, tool_name, arguments, not is_err, status, "EXECUTED" if not is_err else "BACKEND_ERROR", (time.time() - t0) * 1000)
    return JSONResponse({"isError": is_err, "role": role, "result": result}, status_code=200)


async def audit_recent(request: Request):
    valid, role, err = _resolve_role(request)
    if not valid or role != "ADMIN":
        return JSONResponse({"error": "FORBIDDEN", "detail": err or "ADMIN_REQUIRED"}, status_code=403)
    limit = min(int(request.query_params.get("limit", "50")), 200)
    return JSONResponse({"logs": audit_logger.get_recent_logs(limit=limit)})


def _resolve_media_dir() -> Path | None:
    for env_name in ("GATEWAY_MEDIA_DIR", "GATEWAY_MEDIA_FALLBACK_DIR"):
        raw = os.environ.get(env_name, "").strip()
        if raw and Path(raw).is_dir():
            return Path(raw).resolve()
    return None


routes = [
    Route("/health", health, methods=["GET"]),
    Route("/v1/tools", list_tools, methods=["GET"]),
    Route("/v1/tools/call", call_tool, methods=["POST"]),
    Route("/v1/audit/recent", audit_recent, methods=["GET"]),
]

media_dir = _resolve_media_dir()
if media_dir:
    routes.extend([
        Mount("/media/products", StaticFiles(directory=str(media_dir)), name="media_products"),
        Mount("/static/Product_KB", StaticFiles(directory=str(media_dir)), name="static_product_kb"),
        Mount("/Product_KB", StaticFiles(directory=str(media_dir)), name="product_kb"),
        Mount("/media", StaticFiles(directory=str(media_dir)), name="media"),
    ])

app = Starlette(routes=routes)
app.add_middleware(MediaAuthMiddleware)


if __name__ == "__main__":
    host = os.environ.get("GATEWAY_HOST", "127.0.0.1")
    port = int(os.environ.get("GATEWAY_PORT", "8765"))
    uvicorn.run(app, host=host, port=port)
