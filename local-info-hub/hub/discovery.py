"""
Local software discovery helpers shared by all channels.

Everything is derived at runtime from the current machine (drive letters, Windows
known folders, environment variables) so the same code works on any Windows PC
without hard-coded paths.
"""
from __future__ import annotations

import os
import string
from pathlib import Path
from typing import Iterable, List, Optional


def list_drives() -> List[str]:
    """Returns existing Windows drive roots (e.g. C:, D:) with trailing backslash."""
    return [f"{c}:\\" for c in string.ascii_uppercase if Path(f"{c}:\\").exists()]


def documents_dir() -> Path:
    """Returns the current user's Documents folder (follows relocated folders via registry)."""
    try:
        import winreg  # type: ignore

        key_path = r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
            value, _ = winreg.QueryValueEx(key, "Personal")
            candidate = Path(os.path.expandvars(str(value)))
            if candidate.is_dir():
                return candidate
    except Exception:
        pass
    return Path.home() / "Documents"


def unique_paths(paths: Iterable[Path]) -> List[Path]:
    """De-duplicates existing directories while preserving order."""
    seen = set()
    out: List[Path] = []
    for p in paths:
        try:
            if not p.is_dir():
                continue
            key = str(p.resolve()).lower()
        except OSError:
            continue
        if key not in seen:
            seen.add(key)
            out.append(p)
    return out


def find_named_dirs(names: Iterable[str], extra_roots: Optional[Iterable[Path]] = None) -> List[Path]:
    """Looks for directories with the given names at each drive root, Documents and extra roots."""
    found: List[Path] = []
    docs = documents_dir()
    for drive in list_drives():
        d = Path(drive)
        for name in names:
            found.append(d / name)
            found.append(d / "Tencent" / name)
            found.append(d / "Documents" / name)
    for name in names:
        found.append(docs / name)
        found.append(Path.home() / name)
    for r in extra_roots or []:
        for name in names:
            found.append(Path(r) / name)
    return unique_paths(found)
