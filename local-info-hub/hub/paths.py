"""
Central path resolution for Local Info Hub.

All runtime paths derive from the project root (this file's grandparent), so the
whole folder can be copied to any other Windows machine and still work.
Environment overrides:
  LOCAL_HUB_DATA_DIR   — data directory (default: <root>/data)
  LOCAL_HUB_CACHE_DIR  — cache directory (default: <root>/.cache)
  LOCAL_HUB_DB_PATH    — explicit SQLite warehouse path (default: <data>/local_hub.db)
  MAIL_CONFIG       — email channel config path (default: ~/.local-info-hub/config.json)
"""
from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _resolve(env_key: str, default: Path) -> Path:
    raw = os.environ.get(env_key)
    return Path(raw).expanduser() if raw else default


DATA_DIR = _resolve("LOCAL_HUB_DATA_DIR", ROOT / "data")
CACHE_DIR = _resolve("LOCAL_HUB_CACHE_DIR", ROOT / ".cache")
DB_PATH = _resolve("LOCAL_HUB_DB_PATH", DATA_DIR / "local_hub.db")
MAIL_CONFIG_PATH = _resolve("MAIL_CONFIG", Path.home() / ".local-info-hub" / "config.json")


def ensure_runtime_dirs() -> None:
    """Creates data/cache directories on demand (safe to call repeatedly)."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
