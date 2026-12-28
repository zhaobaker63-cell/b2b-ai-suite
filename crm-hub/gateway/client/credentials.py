"""
Zero-dependency Windows Credential Manager binding using Advapi32 via ctypes.
Guarantees credentials are saved in Windows Secure Credential Store (Generic Credentials).
No plaintext files or environment variable fallback.
"""
import ctypes
import os
import sys
from ctypes import wintypes
from typing import Optional

CRED_TYPE_GENERIC = 1
CRED_PERSIST_LOCAL_MACHINE = 2
ERROR_NOT_FOUND = 1168

TARGET_APP_NAME = "Accio_Enterprise_Data_Gateway"

if os.name == "nt":
    class FILETIME(ctypes.Structure):
        _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]

    class CREDENTIALW(ctypes.Structure):
        _fields_ = [
            ("Flags", wintypes.DWORD),
            ("Type", wintypes.DWORD),
            ("TargetName", wintypes.LPWSTR),
            ("Comment", wintypes.LPWSTR),
            ("LastWritten", FILETIME),
            ("CredentialBlobSize", wintypes.DWORD),
            ("CredentialBlob", ctypes.POINTER(ctypes.c_byte)),
            ("Persist", wintypes.DWORD),
            ("AttributeCount", wintypes.DWORD),
            ("Attributes", wintypes.LPVOID),
            ("TargetAlias", wintypes.LPWSTR),
            ("UserName", wintypes.LPWSTR),
        ]

    PCREDENTIALW = ctypes.POINTER(CREDENTIALW)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

    _CredWriteW = advapi32.CredWriteW
    _CredWriteW.argtypes = [PCREDENTIALW, wintypes.DWORD]
    _CredWriteW.restype = wintypes.BOOL

    _CredReadW = advapi32.CredReadW
    _CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(PCREDENTIALW)]
    _CredReadW.restype = wintypes.BOOL

    _CredFree = advapi32.CredFree
    _CredFree.argtypes = [wintypes.LPVOID]
    _CredFree.restype = None

    _CredDeleteW = advapi32.CredDeleteW
    _CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
    _CredDeleteW.restype = wintypes.BOOL


def save_gateway_credential(api_key: str, role: str, server_url: str = "") -> None:
    """Store gateway key securely in Windows Credential Manager."""
    if os.name != "nt":
        raise RuntimeError("Windows Credential Manager is only supported on Windows OS.")

    if not api_key:
        raise ValueError("API Key cannot be empty.")

    raw_bytes = api_key.strip().encode("utf-16le")
    blob_len = len(raw_bytes)
    byte_array = (ctypes.c_byte * blob_len)(*raw_bytes)

    cred = CREDENTIALW()
    cred.Flags = 0
    cred.Type = CRED_TYPE_GENERIC
    cred.TargetName = TARGET_APP_NAME
    cred.Comment = f"Role: {role.upper()} | Server: {server_url}"
    cred.CredentialBlobSize = blob_len
    cred.CredentialBlob = ctypes.cast(byte_array, ctypes.POINTER(ctypes.c_byte))
    cred.Persist = CRED_PERSIST_LOCAL_MACHINE
    cred.UserName = role.upper()

    if not _CredWriteW(ctypes.byref(cred), 0):
        code = ctypes.get_last_error()
        raise RuntimeError(f"Failed to write to Windows Credential Manager. Win32 error: {code}")


def load_gateway_credential() -> Optional[dict]:
    """Retrieve gateway credential from Windows Credential Manager."""
    if os.name != "nt":
        return None

    pcred = PCREDENTIALW()
    if not _CredReadW(TARGET_APP_NAME, CRED_TYPE_GENERIC, 0, ctypes.byref(pcred)):
        code = ctypes.get_last_error()
        if code == ERROR_NOT_FOUND:
            return None
        raise RuntimeError(f"Failed to read from Windows Credential Manager. Win32 error: {code}")

    try:
        cred = pcred.contents
        if not cred.CredentialBlob or cred.CredentialBlobSize == 0:
            return None
        buf = ctypes.string_at(cred.CredentialBlob, cred.CredentialBlobSize)
        api_key = buf.decode("utf-16le")
        return {
            "api_key": api_key,
            "role": cred.UserName or "UNKNOWN",
            "comment": cred.Comment or ""
        }
    finally:
        _CredFree(pcred)


def delete_gateway_credential() -> bool:
    """Remove gateway credential from Windows Credential Manager."""
    if os.name != "nt":
        return False
    return bool(_CredDeleteW(TARGET_APP_NAME, CRED_TYPE_GENERIC, 0))
