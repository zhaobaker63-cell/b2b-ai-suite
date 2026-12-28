"""Shared wire protocol for the RAG worker (Named Pipe) and its STDIO facade.

Wire format (byte-mode pipe): 4-byte little-endian length prefix + UTF-8 JSON.
One request per connection: client writes a framed request, server writes a framed
response, then the connection closes. Kept stdlib+pywin32 only so it runs in the
project-owned rag-venv.
"""
import json
import struct

import win32file

PIPE_NAME = r"\\.\pipe\crm-ai-bridge-rag"
MUTEX_NAME = "Local\\CRM_AI_Bridge_RAG_Worker"

# Service states (also mirrored in the state file for external health checks).
STOPPED = "STOPPED"
STARTING = "STARTING"
READY = "READY"
BUSY = "BUSY"
IDLE = "IDLE"
FAILED = "FAILED"
STATES = (STOPPED, STARTING, READY, BUSY, IDLE, FAILED)

_LEN = struct.Struct("<I")
_MAX_FRAME = 64 * 1024 * 1024
_CHUNK = 65536


def frame(obj):
    data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    if len(data) > _MAX_FRAME:
        raise ValueError("payload too large")
    return _LEN.pack(len(data)) + data


def _read_exact(handle, n):
    buf = b""
    while len(buf) < n:
        want = min(n - len(buf), _CHUNK)
        hr, chunk = win32file.ReadFile(handle, want)
        if hr != 0:
            raise OSError(hr, "pipe read failed")
        if not chunk:
            raise EOFError("pipe closed")
        buf += chunk
    return buf


def read_frame(handle):
    header = _read_exact(handle, _LEN.size)
    (n,) = _LEN.unpack(header)
    if n > _MAX_FRAME:
        raise ValueError("oversized frame")
    return json.loads(_read_exact(handle, n).decode("utf-8"))


def write_frame(handle, obj):
    win32file.WriteFile(handle, frame(obj))


def ok_result(obj):
    return {"ok": True, "result": obj}


def err_result(code, message):
    return {"ok": False, "error": {"code": code, "message": message}}
