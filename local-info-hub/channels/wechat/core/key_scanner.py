"""
WeChat database key scanner and DPAPI cache manager.
Extracts SQLCipher 4 keys from Weixin.exe process memory without DLL injection.
"""
from __future__ import annotations

import os
import re
import sys
import json
import time
import hmac
import struct
import hashlib
import ctypes
from ctypes import wintypes
from pathlib import Path
from typing import Optional, Tuple, Dict, Any, List

from .errors import KeyScanFailedError, DatabaseHMACFailedError, WeChatNotRunningError
from .detector import WeChatDetector

# XOR Mask used in WeChat 4.1.x / 4.2.x memory blob
XOR_MASK = bytes.fromhex(
    "d2c7442458020000004889442450488b"
    "450048844c2448488944254048584c24"
)
CIPHER_NAME = b"com.Tencent.WCDB.Config.Cipher"
LITERAL_RE = re.compile(rb"[xX]'([0-9a-fA-F]{64,192})'")

# Win32 Constants
PROCESS_QUERY_INFORMATION = 0x0400
PROCESS_VM_READ = 0x0010
MEM_COMMIT = 0x1000
PAGE_READABLE = {0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80}
MAX_ADDR = 0x0000_7FFF_FFFF_FFFF
CHUNK_SIZE = 4 * 1024 * 1024
OVERLAP = 4096
NEAR_WINDOW = 256 * 1024

kernel32 = ctypes.windll.kernel32 if sys.platform == "win32" else None
crypt32 = ctypes.windll.crypt32 if sys.platform == "win32" else None


from hub.dpapi import DPAPICache  # shared DPAPI-encrypted key cache


def verify_raw_key_native(key_hex: str, salt_hex: str, db_path: str) -> bool:
    """
    Verifies derived raw key against SQLite database first page via HMAC-SHA512.
    Pure Python standard library implementation, takes <1ms.
    """
    try:
        key = bytes.fromhex(key_hex)
        salt = bytes.fromhex(salt_hex)
    except (TypeError, ValueError):
        return False

    if len(key) != 32 or len(salt) != 16:
        return False

    try:
        with open(db_path, "rb") as handle:
            page = handle.read(4096)
    except OSError:
        return False

    if len(page) < 4096 or page[:16] == b"\x00" * 16:
        return False

    mac_salt = bytes(b ^ 0x3A for b in salt)
    mac_key = hashlib.pbkdf2_hmac("sha512", key, mac_salt, 2, 32)
    reserve = 16 + 64
    reserve = ((reserve + 15) // 16) * 16
    body_end = 4096 - reserve + 16
    mac = hmac.new(mac_key, page[16:body_end], hashlib.sha512)
    mac.update(struct.pack("<I", 1))
    return hmac.compare_digest(mac.digest(), page[body_end : body_end + 64])


def candidates_from_literal(run: str) -> List[Tuple[str, str]]:
    """Extracts (key_hex, salt_hex) candidate pairs from a 64~192 hex string."""
    out = []
    starts = [0]
    if len(run) > 96:
        starts.extend(range(0, len(run) - 63, 32))
        starts.append(len(run) - 64)
    for st in dict.fromkeys(starts):
        if st < 0 or st + 64 > len(run):
            continue
        key_hex = run[st : st + 64].lower()
        try:
            raw = bytes.fromhex(key_hex)
        except ValueError:
            continue
        if len(set(raw)) < 15:
            continue
        salt_hex = run[st + 64 : st + 96].lower() if st + 96 <= len(run) else ""
        out.append((key_hex, salt_hex))
    return out


def xor_unmask(blob: bytes, phase: int = 0) -> bytes:
    n = len(XOR_MASK)
    return bytes(b ^ XOR_MASK[(phase + i) % n] for i, b in enumerate(blob))


def candidates_from_blob(blob: bytes) -> List[Tuple[str, str]]:
    if not blob:
        return []
    hits = []
    seen = set()
    for align in range(len(XOR_MASK)):
        decoded = xor_unmask(blob[align:])
        for m in LITERAL_RE.finditer(decoded):
            for cand in candidates_from_literal(m.group(1).decode("ascii")):
                if cand not in seen:
                    seen.add(cand)
                    hits.append(cand)
    return hits


def derive_key_from_salt(salt_bytes_or_hex: bytes | str, passphrase_hex: str) -> str:
    """Derives database key using PBKDF2-HMAC-SHA512 (256,000 rounds)."""
    salt_bytes = bytes.fromhex(salt_bytes_or_hex) if isinstance(salt_bytes_or_hex, str) else salt_bytes_or_hex
    raw = bytes.fromhex(passphrase_hex)
    return hashlib.pbkdf2_hmac("sha512", raw, salt_bytes, 256000, 32).hex()


class WeChatKeyScanner:
    """Scans and extracts WeChat encryption keys."""

    def __init__(self, cache_dir: Optional[Path] = None):
        self.cache = DPAPICache(cache_dir / "keys.enc" if cache_dir else None)
        self._setup_win32()

    def _setup_win32(self):
        if not kernel32:
            return
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.ReadProcessMemory.argtypes = [
            wintypes.HANDLE,
            wintypes.LPCVOID,
            wintypes.LPVOID,
            ctypes.c_size_t,
            ctypes.POINTER(ctypes.c_size_t),
        ]
        kernel32.ReadProcessMemory.restype = wintypes.BOOL
        kernel32.VirtualQueryEx.argtypes = [
            wintypes.HANDLE,
            wintypes.LPCVOID,
            ctypes.c_void_p,
            ctypes.c_size_t,
        ]
        kernel32.VirtualQueryEx.restype = ctypes.c_size_t
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    @staticmethod
    def read_db_salt(db_path: str) -> str:
        """Reads 16-byte salt from the header of an encrypted SQLite database."""
        with open(db_path, "rb") as f:
            salt = f.read(16)
        if len(salt) != 16 or salt == b"\x00" * 16:
            raise ValueError(f"数据库文件头损坏或不是有效的 SQLCipher 数据库: {db_path}")
        return salt.hex().lower()

    def _scan_pid_memory(self, pid: int, timeout_sec: float = 30.0) -> List[Tuple[str, str]]:
        """Scans a single PID and returns raw (key_hex, salt_hex) candidates."""
        handle = kernel32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, False, pid)
        if not handle:
            return []

        start_time = time.time()
        prefixes = [
            bytes(b ^ XOR_MASK[(align + i) % len(XOR_MASK)] for i, b in enumerate(b"x'"))
            for align in range(len(XOR_MASK))
        ]

        found: List[Tuple[str, str]] = []
        seen = set()
        near_hits = []

        try:
            addr = 0x10000
            mbi = MEMORY_BASIC_INFORMATION()

            while addr < MAX_ADDR:
                if time.time() - start_time > timeout_sec:
                    break
                if not kernel32.VirtualQueryEx(handle, ctypes.c_void_p(addr), ctypes.byref(mbi), ctypes.sizeof(mbi)):
                    break

                base = mbi.BaseAddress or 0
                size = mbi.RegionSize or 0
                if size == 0:
                    break

                if mbi.State == MEM_COMMIT and (mbi.Protect & 0xFF) in PAGE_READABLE:
                    offset = 0
                    while offset < size:
                        if time.time() - start_time > timeout_sec:
                            break
                        want = min(CHUNK_SIZE + OVERLAP, size - offset)
                        if want <= 0:
                            break

                        buf = ctypes.create_string_buffer(want)
                        got = ctypes.c_size_t(0)
                        if kernel32.ReadProcessMemory(handle, ctypes.c_void_p(base + offset), buf, want, ctypes.byref(got)):
                            data = buf.raw[: got.value]
                            if data:
                                # 1. Masked x' prefixes
                                for phase, pfx in enumerate(prefixes):
                                    pos = data.find(pfx)
                                    while pos >= 0:
                                        chunk_sub = data[pos : pos + 1024]
                                        unmasked = xor_unmask(chunk_sub, phase)
                                        m = LITERAL_RE.match(unmasked)
                                        if m:
                                            for cand in candidates_from_literal(m.group(1).decode("ascii")):
                                                if cand not in seen:
                                                    seen.add(cand)
                                                    found.append(cand)
                                        pos = data.find(pfx, pos + 1)

                                # 2. Plain literal x'...'
                                for m in LITERAL_RE.finditer(data):
                                    for cand in candidates_from_literal(m.group(1).decode("ascii")):
                                        if cand not in seen:
                                            seen.add(cand)
                                            found.append(cand)

                                # 3. Cipher name proximity
                                at = data.find(CIPHER_NAME)
                                if at >= 0:
                                    near_hits.append((base + offset + at, at))
                                    for cand in candidates_from_blob(data[max(0, at - 4096) : at + 4096]):
                                        if cand not in seen:
                                            seen.add(cand)
                                            found.append(cand)
                        offset += CHUNK_SIZE
                addr = base + size

            # Near windows
            for full_addr, _ in near_hits[:4]:
                window = ctypes.create_string_buffer(NEAR_WINDOW * 2)
                got_near = ctypes.c_size_t(0)
                if kernel32.ReadProcessMemory(handle, ctypes.c_void_p(max(0, full_addr - NEAR_WINDOW)), window, NEAR_WINDOW * 2, ctypes.byref(got_near)):
                    wdata = window.raw[: got_near.value]
                    for cand in candidates_from_blob(wdata):
                        if cand not in seen:
                            seen.add(cand)
                            found.append(cand)
        finally:
            kernel32.CloseHandle(handle)

        return found

    def scan_and_verify_storage(self, db_storage_path: str, pids: Optional[List[int]] = None) -> Dict[str, str]:
        """
        Scans Weixin.exe memory and verifies against all databases in db_storage.
        Returns: {salt_hex: verified_key_hex}
        """
        storage = Path(db_storage_path)
        if not storage.is_dir():
            raise FileNotFoundError(f"db_storage 目录不存在: {storage}")

        # 1. Map all local databases by salt
        by_salt: Dict[str, List[Path]] = {}
        for db in storage.rglob("*.db"):
            if db.name.lower() in ("message_fts.db", "message_resource.db"):
                continue
            try:
                salt = self.read_db_salt(str(db))
                by_salt.setdefault(salt, []).append(db)
            except Exception:
                continue

        # 2. Check DPAPI cache
        cached = self.cache.load_cache()
        verified: Dict[str, str] = {}
        for salt_hex, dbs in by_salt.items():
            if salt_hex in cached:
                key_hex = cached[salt_hex]
                if verify_raw_key_native(key_hex, salt_hex, str(dbs[0])):
                    verified[salt_hex] = key_hex

        # If all salts already verified from cache, return immediately
        if len(verified) == len(by_salt) and len(by_salt) > 0:
            return verified

        # 3. Memory scan across PIDs
        if pids is None:
            pids = WeChatDetector.get_weixin_pids()
        if not pids:
            raise WeChatNotRunningError("未检测到运行中的 Weixin.exe 进程。")

        for pid in pids[:4]:
            candidates = self._scan_pid_memory(pid)
            new_verified = {}
            for key_hex, salt_hex in candidates:
                # If candidate carries salt, verify against target salt databases
                if salt_hex and salt_hex in by_salt:
                    target_dbs = by_salt[salt_hex]
                    if salt_hex not in verified:
                        for db_path in target_dbs[:2]:
                            if verify_raw_key_native(key_hex, salt_hex, str(db_path)):
                                verified[salt_hex] = key_hex
                                new_verified[salt_hex] = key_hex
                                break

            if new_verified:
                self.cache.save_keys(new_verified)

            # If we already have covered the main message databases, can exit
            if len(verified) >= len(by_salt) and len(by_salt) > 0:
                break

        return verified

    def resolve_key(self, target_db_path: str) -> Tuple[str, str, str]:
        """
        Retrieves the verified key for target_db_path.
        Returns: (key_hex, salt_hex, source: 'cache' | 'memory_scan')
        """
        target_salt = self.read_db_salt(target_db_path)

        # 1. Try cache
        cached_keys = self.cache.load_cache()
        if target_salt in cached_keys:
            key_hex = cached_keys[target_salt]
            if verify_raw_key_native(key_hex, target_salt, target_db_path):
                return key_hex, target_salt, "cache"

        # 2. Scan memory
        db_storage_dir = Path(target_db_path).parent.parent
        verified = self.scan_and_verify_storage(str(db_storage_dir))
        if target_salt in verified:
            return verified[target_salt], target_salt, "memory_scan"

        raise KeyScanFailedError(f"未能获取数据库 {Path(target_db_path).name} 的有效解密密钥。")
