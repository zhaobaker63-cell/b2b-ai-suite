"""Business-service boundary shared by the local query backends."""
import hashlib
import hmac
import secrets
from typing import Protocol


class DataRepository(Protocol):
    audit: list[dict]

    def read(self, tool: str, params: list, limit: int) -> list[dict]: ...

    def parameter_count(self, tool: str) -> int: ...

    def read_evidence(self, key: str, fallback: str) -> dict: ...


class RelationshipUnavailable(ValueError):
    """A required business join has not been verified for this copy."""


class SessionHandles:
    def __init__(self, allow_raw_ids=False):
        self.key = secrets.token_bytes(32)
        self.values = {}
        self.allow_raw_ids = allow_raw_ids

    def alias(self, kind, value):
        if value is None:
            return None
        token = kind + "-" + hmac.new(self.key, f"{kind}/{value}".encode(), hashlib.sha256).hexdigest()[:24]
        if token not in self.values and len(self.values) >= 2048:
            self.values.pop(next(iter(self.values)))
        self.values[token] = value
        return token

    def resolve(self, kind, value):
        if self.allow_raw_ids and type(value) is int and 1 <= value <= 2147483647:
            return value
        if not isinstance(value, str) or not value.startswith(kind + "-") or value not in self.values:
            error = ValueError(f"Use a {kind} alias returned by this session")
            error.code = "ID_UNRESOLVED"
            error.details = {"accepted_identity": "positive integer ID or an alias returned by the same MCP session"}
            raise error
        return self.values[value]

    def redact(self, rows, expose_ids=False):
        for row in rows:
            for field in list(row):
                if field.endswith("_key"):
                    kind = field[:-4]
                    value = row.pop(field)
                    if expose_ids:
                        row["sku" if kind == "sku" else kind + "_id"] = value
                    row[kind + "_alias"] = self.alias(kind, value)
        return rows
