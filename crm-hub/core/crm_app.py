"""Windows desktop and local MCP entry points."""
import argparse
import json
import os
import sys
from pathlib import Path


def hide_private_console():
    if os.name != "nt" or not getattr(sys, "frozen", False):
        return
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.windll.kernel32
    kernel.GetConsoleWindow.restype = wintypes.HWND
    if kernel.GetConsoleProcessList((wintypes.DWORD * 2)(), 2) == 1:
        window = kernel.GetConsoleWindow()
        if window:
            ctypes.windll.user32.ShowWindow(window, 0)


def main():
    from crm_updater_gui.controller import Controller

    parser = argparse.ArgumentParser(description="CRM 数据更新助手")
    parser.add_argument("--state-dir", type=Path, help="Use an alternate per-user configuration directory")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--mcp", action="store_true")
    group.add_argument("--check", action="store_true")
    group.add_argument("--update", action="store_true")
    group.add_argument("--rollback", action="store_true")
    group.add_argument("--self-test", action="store_true")
    parser.add_argument("--candidate", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.candidate and not args.mcp:
        parser.error("Candidate catalogs are only for MCP verification")
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    controller = Controller(args.state_dir)
    if args.mcp:
        controller.mcp(args.candidate).run(transport="stdio")
        return 0
    if args.self_test:
        import tkinter as tk
        import pyodbc
        import win32cred
        import win32security
        import mcp
        from crm_updater_gui.gui import Desktop
        root = tk.Tk()
        root.withdraw()
        Desktop(root, controller)
        root.update_idletasks()
        root.destroy()
        print(json.dumps({"status": "PASS", "frozen": bool(getattr(sys, "frozen", False)),
                          "desktop": "PASS", "runtime": sys.version.split()[0], "config_path": str(controller.config_path)}, ensure_ascii=False))
        return 0
    if args.check or args.update or args.rollback:
        if args.check:
            result = controller.preflight(controller.load() or controller.default_settings())
            code = 0 if result["ok"] else 1
        else:
            result = (controller.rollback if args.rollback else controller.update)(lambda text: print(text, file=sys.stderr, flush=True))
            code = 1 if result["status"] == "FAILED" else 0
        print(json.dumps(result, ensure_ascii=False))
        return code
    hide_private_console()
    from crm_updater_gui.gui import run
    run(controller)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
