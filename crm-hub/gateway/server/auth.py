"""
Key management & verification module (HMAC-SHA256 hashed storage).
Zero plaintext keys stored on server. Configure GATEWAY_HMAC_SALT via environment variable in production.
"""
import hashlib
import hmac
import json
import os
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

DEFAULT_STORE_PATH = Path(os.environ.get("GATEWAY_KEYS_STORE", Path(__file__).resolve().parent / "private" / "keys_store.json"))
_ENV_SALT = os.environ.get("GATEWAY_HMAC_SALT", "")
HMAC_SALT = _ENV_SALT.encode("utf-8") if _ENV_SALT else b"CHANGE_ME_SET_GATEWAY_HMAC_SALT_IN_ENV"

VALID_ROLES = {"SALES", "PURCHASE", "ADMIN"}


def hash_key(raw_key: str) -> str:
    """Hash raw key with HMAC-SHA256."""
    return hmac.new(HMAC_SALT, raw_key.strip().encode("utf-8"), hashlib.sha256).hexdigest()


class KeyManager:
    def __init__(self, store_path: Path = DEFAULT_STORE_PATH):
        self.store_path = Path(store_path)
        self.store_path.parent.mkdir(parents=True, exist_ok=True)
        self._ensure_store()

    def _ensure_store(self):
        if not self.store_path.exists():
            initial_data = {
                "version": 1,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "keys": {},
            }
            self.store_path.write_text(json.dumps(initial_data, indent=2, ensure_ascii=False), encoding="utf-8")

    def _load(self) -> Dict[str, Any]:
        return json.loads(self.store_path.read_text(encoding="utf-8"))

    def _save(self, data: Dict[str, Any]):
        self.store_path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")

    def generate_key(self, role: str, note: str = "") -> Tuple[str, str]:
        role_upper = role.upper()
        if role_upper not in VALID_ROLES:
            raise ValueError(f"Invalid role: {role}. Must be one of {VALID_ROLES}")
        raw_key = f"{role_upper}_KEY_{secrets.token_urlsafe(32)}"
        key_id = f"kid_{secrets.token_hex(6)}"
        k_hash = hash_key(raw_key)
        data = self._load()
        data["keys"][key_id] = {
            "key_id": key_id,
            "role": role_upper,
            "key_hash": k_hash,
            "status": "ACTIVE",
            "note": note,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "revoked_at": None,
        }
        self._save(data)
        return key_id, raw_key

    def verify_key(self, raw_key: str) -> Tuple[bool, Optional[str], Optional[str]]:
        if not raw_key or not isinstance(raw_key, str):
            return False, None, "MISSING_OR_INVALID_KEY_FORMAT"
        k_hash = hash_key(raw_key)
        data = self._load()
        for _kid, entry in data.get("keys", {}).items():
            if hmac.compare_digest(entry["key_hash"], k_hash):
                if entry.get("status") == "ACTIVE":
                    return True, entry["role"], None
                return False, entry["role"], f"KEY_STATUS_{entry.get('status', 'REVOKED')}"
        return False, None, "KEY_NOT_FOUND_OR_INVALID"

    def revoke_key(self, key_id: str) -> bool:
        data = self._load()
        if key_id in data.get("keys", {}):
            data["keys"][key_id]["status"] = "REVOKED"
            data["keys"][key_id]["revoked_at"] = datetime.now(timezone.utc).isoformat()
            self._save(data)
            return True
        return False

    def list_keys_meta(self) -> Dict[str, Any]:
        data = self._load()
        return {
            kid: {
                "key_id": entry["key_id"],
                "role": entry["role"],
                "status": entry["status"],
                "note": entry.get("note", ""),
                "created_at": entry["created_at"],
                "revoked_at": entry.get("revoked_at"),
            }
            for kid, entry in data.get("keys", {}).items()
        }
