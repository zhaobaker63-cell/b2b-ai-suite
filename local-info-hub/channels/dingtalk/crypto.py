"""
DingTalk database page decryptor (AES-128-ECB, 4096-byte pages).
Key = MD5(uid).hexdigest()[:16] as ASCII bytes.
"""
from __future__ import annotations

import hashlib
import os
import tempfile
from pathlib import Path
from typing import Optional

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

PAGE_SIZE = 4096


class DingTalkDecryptor:
    """Decrypts DingTalk V2 AES-128-ECB encrypted SQLite databases."""

    @staticmethod
    def derive_v2_key(uid: str) -> bytes:
        """DingTalk V2 key: MD5(uid).hexdigest()[:16] as ASCII bytes."""
        return hashlib.md5(uid.encode("utf-8")).hexdigest()[:16].encode("ascii")

    @classmethod
    def decrypt_database(cls, encrypted_db_path: Path | str, uid: str, dest_path: Optional[Path | str] = None) -> Path:
        """
        Decrypts 4096-byte pages using AES-128-ECB into a plain SQLite database.
        Returns the path to the decrypted database file.
        """
        src = Path(encrypted_db_path)
        if not src.is_file():
            raise FileNotFoundError(f"DingTalk database not found: {src}")

        key = cls.derive_v2_key(uid)
        cipher = Cipher(algorithms.AES(key), modes.ECB())

        if dest_path is None:
            tmp_fd, tmp_file = tempfile.mkstemp(prefix=f"dt_{src.stem}_", suffix=".db")
            os.close(tmp_fd)
            dest = Path(tmp_file)
        else:
            dest = Path(dest_path)

        with open(src, "rb") as fin, open(dest, "wb") as fout:
            while True:
                chunk = fin.read(PAGE_SIZE)
                if not chunk:
                    break
                if len(chunk) == PAGE_SIZE:
                    decryptor = cipher.decryptor()
                    dec_chunk = decryptor.update(chunk) + decryptor.finalize()
                    fout.write(dec_chunk)
                else:
                    fout.write(chunk)

        return dest
