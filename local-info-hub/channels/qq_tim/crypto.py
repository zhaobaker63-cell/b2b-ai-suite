"""
QQ / TIM SQLite page decryptor (XXTEA / btea, 8192-byte pages by default).
Supports Msg3.0.db and Msg3.0index.db ("SQLite header 3" format).
"""
from __future__ import annotations

import struct
from pathlib import Path

DELTA = 0x9E3779B9
DEFAULT_PAGE_SIZE = 8192
EXT_HEADER_SIZE = 1024


def xxtea_decrypt_page(data: bytes, key_words: tuple[int, int, int, int]) -> bytes:
    """Decrypts an encrypted SQLite page using TIM/QQ little-endian XXTEA (btea)."""
    n = len(data) // 4
    if n <= 1:
        return data
    v = list(struct.unpack(f"<{n}I", data[: n * 4]))
    q = 6 + 52 // n
    sum_val = (q * DELTA) & 0xFFFFFFFF
    y = v[0]
    while sum_val != 0:
        e = (sum_val >> 2) & 3
        for p in range(n - 1, 0, -1):
            z = v[p - 1]
            mx = (
                (((z >> 5) ^ (y << 2)) + ((y >> 3) ^ (z << 4)))
                ^ ((sum_val ^ y) + (key_words[(p & 3) ^ e] ^ z))
            ) & 0xFFFFFFFF
            v[p] = (v[p] - mx) & 0xFFFFFFFF
            y = v[p]
        z = v[n - 1]
        mx = (
            (((z >> 5) ^ (y << 2)) + ((y >> 3) ^ (z << 4)))
            ^ ((sum_val ^ y) + (key_words[(0 & 3) ^ e] ^ z))
        ) & 0xFFFFFFFF
        v[0] = (v[0] - mx) & 0xFFFFFFFF
        y = v[0]
        sum_val = (sum_val - DELTA) & 0xFFFFFFFF
    out = struct.pack(f"<{n}I", *v)
    if len(data) > n * 4:
        out += data[n * 4 :]
    return out


def decrypt_tim_sqlite(src_path: Path, key_hex: str, dst_path: Path, page_size: int = DEFAULT_PAGE_SIZE) -> None:
    """Decrypts a TIM/QQ SQLite header 3 database to a temporary plaintext SQLite file."""
    key_bytes = bytes.fromhex(key_hex)
    if len(key_bytes) != 16:
        raise ValueError(f"TIM 解密密钥长度必须为 16 字节，实际 {len(key_bytes)} 字节")
    key_words = struct.unpack("<4I", key_bytes)

    with open(src_path, "rb") as fin, open(dst_path, "wb") as fout:
        header = fin.read(EXT_HEADER_SIZE)
        if not header.startswith(b"SQLite header 3"):
            raise RuntimeError(f"不支持的数据库头格式: {src_path}")
        first = True
        while True:
            chunk = fin.read(page_size)
            if not chunk:
                break
            if len(chunk) == page_size:
                dec = xxtea_decrypt_page(chunk, key_words)
            else:
                dec = chunk
            if first:
                if not dec.startswith(b"SQLite format 3\x00"):
                    raise RuntimeError(f"解密校验失败（page 1 不是有效的 SQLite 头）: {src_path}")
                first = False
            fout.write(dec)
