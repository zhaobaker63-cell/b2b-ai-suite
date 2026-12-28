"""Shared identifier and durable local JSON helpers."""
import json
from uuid import uuid4


def ident(value):
    if not value or len(value) > 128 or any(ord(c) < 32 for c in value):
        raise ValueError("Invalid SQL identifier")
    return "[" + value.replace("]", "]]") + "]"


def literal(value):
    return "N'" + str(value).replace("'", "''") + "'"


def write_json(path, value):
    temp = path.with_name(uuid4().hex + ".tmp")
    try:
        with temp.open("x", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, allow_nan=False, indent=2)
        temp.replace(path)
    finally:
        if temp.exists():
            temp.unlink()
