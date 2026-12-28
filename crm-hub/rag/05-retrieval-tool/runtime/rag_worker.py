"""Persistent single-instance RAG worker (E5 + FAISS) behind a local Named Pipe.

Why this exists: the STDIO MCP facade must answer the platform's ``initialize``
handshake quickly, but loading E5+FAISS can exceed the Accio gateway's ~30s proxy
budget under memory pressure. This worker loads the model exactly once and serves
``query`` / ``product`` / ``ping`` over ``\\\\.\\pipe\\crm-ai-bridge-rag``, so every
platform facade (Accio/Codex/generic) shares one model instance and never pays a
cold start inside its own handshake.

State machine: STOPPED -> STARTING -> READY <-> BUSY -> IDLE -> STOPPED | FAILED.

Single instance is enforced by a machine-wide named mutex. Memory-aware idle exit:
when physical memory is abundant the worker stays warm up to ``--idle-exit``; when
free memory drops below ``--pressure-free-mb`` it exits after a shorter
``--pressure-idle-s`` of idle to release the model footprint.
"""
import argparse
import ctypes
import json
import os
import sys
import threading
import time
from pathlib import Path

import pywintypes
import win32api
import win32event
import win32file
import win32pipe

from worker_protocol import (
    PIPE_NAME, MUTEX_NAME, STOPPED, STARTING, READY, BUSY, IDLE, FAILED,
    read_frame, write_frame, ok_result, err_result,
)

REPO = Path(__file__).resolve().parents[2]          # private/worktrees/product-rag-v2
PROJECT_ROOT = REPO.parents[2]                       # D:\DAI ProjectsCRM AI Bridge
sys.path[:0] = [str(REPO), str(REPO / "04-search/runtime"), str(Path(__file__).parent)]
sys.dont_write_bytecode = True


class _MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [
        ("dwLength", ctypes.c_uint32), ("dwMemoryLoad", ctypes.c_uint32),
        ("ullTotalPhys", ctypes.c_uint64), ("ullAvailPhys", ctypes.c_uint64),
        ("ullTotalPageFile", ctypes.c_uint64), ("ullAvailPageFile", ctypes.c_uint64),
        ("ullTotalVirtual", ctypes.c_uint64), ("ullAvailVirtual", ctypes.c_uint64),
        ("ullAvailExtendedVirtual", ctypes.c_uint64),
    ]


def available_bytes():
    m = _MEMORYSTATUSEX()
    m.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
    ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
    return int(m.ullAvailPhys)


class RagWorker:
    def __init__(self, root, model_dir, state_file, idle_exit, pressure_free_mb, pressure_idle_s):
        self.root = Path(root).resolve()
        self.model_dir = Path(model_dir).resolve() if model_dir else None
        self.state_file = Path(state_file)
        self.idle_exit = idle_exit
        self.pressure_free_mb = pressure_free_mb
        self.pressure_idle_s = pressure_idle_s
        self.state = STOPPED
        self.service = None
        self.failure = None
        self._lock = threading.RLock()
        self._last_activity = time.time()
        self._stop = threading.Event()
        self._stop_file = self.state_file.with_name("rag-worker.stop")

    # ---- state ----
    def _set_state(self, state):
        self.state = state
        self._write_state()

    def _write_state(self):
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "state": self.state, "pid": os.getpid(), "ts": time.time(),
                "model_loaded": self.state in (READY, BUSY, IDLE),
            }
            self.state_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass

    # ---- model warmup (background) ----
    def _warmup(self):
        self._set_state(STARTING)
        try:
            from retrieval import RetrievalService
            self.service = RetrievalService(self.root, self.model_dir)
            self.service.warmup()
            self._set_state(READY)
        except Exception as exc:  # noqa: BLE001 - keep diagnostics local, no stack to log
            self.failure = str(exc)
            self._set_state(FAILED)

    # ---- request dispatch ----
    def _handle(self, obj):
        method = obj.get("method")
        if method == "ping":
            return ok_result({
                "state": self.state, "pid": os.getpid(),
                "model_loaded": self.state in (READY, BUSY, IDLE),
            })
        if method == "shutdown":
            self._stop.set()
            return ok_result({"state": STOPPED})
        if method not in ("query", "product"):
            return err_result("UNKNOWN_METHOD", "Unknown worker method: %r" % method)
        if self.state == FAILED:
            return err_result("FAILED", "RAG worker failed to start: %s" % (self.failure or "unknown"))
        if self.state not in (READY, IDLE, BUSY):
            return err_result(self.state, "RAG service not ready (state=%s)" % self.state)
        with self._lock:
            self._set_state(BUSY)
            try:
                params = obj.get("params") or {}
                if method == "query":
                    result = self.service.query(params["request"], int(params.get("limit", 5)))
                else:
                    result = self.service.product(params["product_id"])
                self._last_activity = time.time()
                return ok_result(result)
            except ValueError as exc:
                return err_result("INVALID_ARGUMENTS", str(exc))
            except Exception as exc:  # noqa: BLE001
                return err_result("QUERY_UNAVAILABLE", str(exc))
            finally:
                self._set_state(READY)

    # ---- idle / memory-aware exit ----
    def _idle_loop(self):
        while not self._stop.is_set():
            self._stop.wait(5)
            if self._stop_file.exists():
                self._log("stop file present; shutting down")
                self._set_state(STOPPED)
                os._exit(0)
            if self.state == FAILED:
                # Don't linger in FAILED forever; exit after a grace period.
                if time.time() - self._last_activity > 120:
                    break
                continue
            idle = time.time() - self._last_activity
            if idle >= self.idle_exit:
                self._log("exiting after %ds idle" % int(idle))
                break
            avail = available_bytes()
            if avail < self.pressure_free_mb and idle >= self.pressure_idle_s:
                self._log("memory-aware early exit: %d MB free < %d MB and %ds idle"
                          % (avail // (1024 * 1024), self.pressure_free_mb // (1024 * 1024), int(idle)))
                break
        # Immediate exit releases the E5/FAISS footprint (threads may be blocked on
        # a pipe accept, so a normal return cannot guarantee prompt teardown).
        self._set_state(STOPPED)
        os._exit(0)

    def _log(self, msg):
        try:
            log = self.state_file.with_name("rag-worker.log")
            with open(log, "a", encoding="utf-8") as fh:
                fh.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
        except Exception:
            pass

    # ---- serve loop ----
    def serve(self):
        threading.Thread(target=self._warmup, name="rag-warmup", daemon=True).start()
        threading.Thread(target=self._idle_loop, name="rag-idle", daemon=True).start()
        while not self._stop.is_set():
            try:
                handle = win32pipe.CreateNamedPipe(
                    PIPE_NAME, win32pipe.PIPE_ACCESS_DUPLEX,
                    win32pipe.PIPE_TYPE_BYTE | win32pipe.PIPE_READMODE_BYTE | win32pipe.PIPE_WAIT,
                    win32pipe.PIPE_UNLIMITED_INSTANCES, 65536, 65536, 2000, None)
            except pywintypes.error:
                self._log("failed to create pipe; aborting")
                self._set_state(FAILED)
                return
            # Block until a client connects (a short timeout keeps the stop flag responsive).
            hr = win32pipe.ConnectNamedPipe(handle, None)
            if hr not in (0, 535):  # 535 = ERROR_PIPE_CONNECTED
                win32file.CloseHandle(handle)
                continue
            try:
                obj = read_frame(handle)
                resp = self._handle(obj)
                write_frame(handle, resp)
            except EOFError:
                pass
            except Exception as exc:  # noqa: BLE001
                try:
                    write_frame(handle, err_result("INTERNAL", str(exc)))
                except Exception:
                    pass
            finally:
                try:
                    win32file.FlushFileBuffers(handle)
                except Exception:
                    pass
                win32file.CloseHandle(handle)
                if self._stop.is_set():
                    break
        self._set_state(STOPPED)


def acquire_single_instance():
    handle = win32event.CreateMutex(None, False, MUTEX_NAME)
    if win32api.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        return None
    return handle


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--model-dir", type=Path)
    parser.add_argument("--state-file", type=Path,
                        default=PROJECT_ROOT / "04-运行环境" / "keepalive" / "rag-worker-state.json")
    parser.add_argument("--idle-exit", type=int, default=int(os.environ.get("RAG_IDLE_EXIT", "600")))
    parser.add_argument("--pressure-free-mb", type=int, default=1536)
    parser.add_argument("--pressure-idle-s", type=int, default=120)
    args = parser.parse_args()

    mutex = acquire_single_instance()
    if mutex is None:
        # Another worker already holds the model; never load a second copy.
        print("rag_worker: another worker already running; exiting (single instance).", file=sys.stderr, flush=True)
        return 0

    worker = RagWorker(args.root, args.model_dir, args.state_file,
                       max(args.idle_exit, 0), args.pressure_free_mb * 1024 * 1024, args.pressure_idle_s)
    if args.idle_exit == 0:
        worker.idle_exit = float("inf")
    worker.serve()
    win32api.CloseHandle(mutex)


if __name__ == "__main__":
    main()
