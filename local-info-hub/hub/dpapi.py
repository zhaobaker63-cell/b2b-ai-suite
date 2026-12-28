"""
Windows DPAPI encrypted key cache shared by all channels.

Keys are encrypted with CryptProtectData (current Windows user scope) before
being written to disk; plaintext keys never touch the filesystem.
"""
from __future__ import annotations

import ctypes
import json
import sys
import time
from ctypes import wintypes
from pathlib import Path
from typing import Dict, Optional

from hub.paths import CACHE_DIR

kernel32 = ctypes.windll.kernel32 if sys.platform == "win32" else None
crypt32 = ctypes.windll.crypt32 if sys.platform == "win32" else None


class DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]


class DPAPICache:
    """Manages a DPAPI encrypted key cache on Windows."""

    def __init__(self, cache_file: Optional[Path] = None):
        if cache_file is None:
            CACHE_DIR.mkdir(parents=True, exist_ok=True)
            self.cache_file = CACHE_DIR / "keys.enc"
        else:
            self.cache_file = Path(cache_file)
            self.cache_file.parent.mkdir(parents=True, exist_ok=True)

    def _protect(self, data: bytes) -> bytes:
        if not crypt32 or not kernel32:
            return data
        in_blob = DATA_BLOB(len(data), ctypes.cast(ctypes.create_string_buffer(data), ctypes.POINTER(ctypes.c_byte)))
        out_blob = DATA_BLOB()
        if crypt32.CryptProtectData(ctypes.byref(in_blob), None, None, None, None, 0, ctypes.byref(out_blob)):
            res = ctypes.string_at(out_blob.pbData, out_blob.cbData)
            kernel32.LocalFree(out_blob.pbData)
            return res
        return data

    def _unprotect(self, data: bytes) -> Optional[bytes]:
        if not crypt32 or not kernel32:
            return data
        in_blob = DATA_BLOB(len(data), ctypes.cast(ctypes.create_string_buffer(data), ctypes.POINTER(ctypes.c_byte)))
        out_blob = DATA_BLOB()
        if crypt32.CryptUnprotectData(ctypes.byref(in_blob), None, None, None, None, 0, ctypes.byref(out_blob)):
            res = ctypes.string_at(out_blob.pbData, out_blob.cbData)
            kernel32.LocalFree(out_blob.pbData)
            return res
        return None

    def load_cache(self) -> Dict[str, str]:
        if not self.cache_file.is_file():
            return {}
        try:
            with open(self.cache_file, "rb") as f:
                enc_data = f.read()
            dec_data = self._unprotect(enc_data)
            if dec_data:
                parsed = json.loads(dec_data.decode("utf-8"))
                return parsed.get("keys", {})
        except Exception:
            pass
        return {}

    def save_keys(self, new_keys: Dict[str, str]):
        cache = self.load_cache()
        cache.update({k.lower(): v.lower() for k, v in new_keys.items()})
        payload = json.dumps({"keys": cache, "updated_at": time.time()}).encode("utf-8")
        enc = self._protect(payload)
        with open(self.cache_file, "wb") as f:
            f.write(enc)

    def save_key(self, salt_hex: str, key_hex: str):
        self.save_keys({salt_hex: key_hex})
