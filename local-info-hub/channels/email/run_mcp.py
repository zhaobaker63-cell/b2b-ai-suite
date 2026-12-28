"""Standalone stdio launcher for the email channel (optional, for email-only use).

The unified entry point is ``run_hub_mcp.py`` at the project root; this launcher
exists so the email channel can also be registered on its own.
"""
from __future__ import annotations

import os
import runpy
import sys
from pathlib import Path

CHANNEL_ROOT = Path(__file__).resolve().parent
if str(CHANNEL_ROOT) not in sys.path:
    sys.path.insert(0, str(CHANNEL_ROOT))
os.environ.setdefault("PYTHONUTF8", "1")

if __name__ == "__main__":
    runpy.run_module("mailbox_mcp", run_name="__main__")
