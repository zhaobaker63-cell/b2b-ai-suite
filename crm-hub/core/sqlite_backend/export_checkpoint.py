"""Durable, private checkpoints for one audited SQL source snapshot."""
from dataclasses import dataclass, field
from hashlib import sha256
import json
import os
import re

from .analytics import ORDERS
from .queries import document_plans


MAX_EVENT_BYTES = 32_000_000
PAGE_SIZE = 64
EMPTY_CHAIN = "0" * 64
EXPORT_FORMAT = 1
IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
PROJECTION_KEYS = {
    name: plan.unique_indexes[0][0]
    for name, plan in document_plans().items() if plan.unique_indexes
}
PROJECTION_KEYS[ORDERS] = "purchase_line_id"


def canonical(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def hash_row(hasher, row):
    hasher.update((canonical(list(row)) + "\n").encode("utf-8"))


def batch_digest(rows):
    digest = sha256()
    for row in rows:
        hash_row(digest, row)
    return digest.hexdigest()


def extend_chain(chain, digest):
    return sha256(bytes.fromhex(chain) + bytes.fromhex(digest)).hexdigest()


def projection_key(name):
    if name in PROJECTION_KEYS:
        return PROJECTION_KEYS[name]
    if name == "_verify_top" or re.fullmatch(r"_verify_factory_[1-9][0-9]*", name):
        return None
    raise ValueError("Unapproved source projection")


@dataclass
class Projection:
    columns: list[str]
    types: list[str]
    key: str | None
    count: int = 0
    batches: int = 0
    last_key: int | None = None
    chain: str = EMPTY_CHAIN
    done: bool = False
    full_digest: object = field(default_factory=sha256, repr=False)

    def cursor(self):
        return {"columns": self.columns, "source_types": self.types, "count": self.count,
                "batches": self.batches, "last_key": self.last_key, "chain": self.chain,
                "done": self.done}


class ExportCheckpoint:
    def __init__(self, path, source, validate_value):
        self.path = path
        self.header = {"format": EXPORT_FORMAT, "source": source}
        self.validate_value = validate_value
        self.metadata = None
        self.tables = {}
        self.current = None
        self.customers = set()
        self.complete = False
        # The writer's conversion lock serializes access to this unpublished
        # journal. A partial final line is the only discarded crash residue.
        with path.open("a+b") as file:
            file.seek(0)
            if not file.readline(1):
                self.write(file, {"checkpoint": self.header})
                return
            file.seek(0)
            if self.read_line(file) != {"checkpoint": self.header}:
                raise ValueError("Export checkpoint belongs to another source or format")
            while True:
                offset = file.tell()
                line = file.readline(MAX_EVENT_BYTES + 1)
                if not line:
                    break
                if len(line) > MAX_EVENT_BYTES:
                    raise ValueError("Oversized export checkpoint record")
                if not line.endswith(b"\n"):
                    file.truncate(offset)
                    os.fsync(file.fileno())
                    break
                self.accept(json.loads(line))

    @staticmethod
    def read_line(file):
        line = file.readline(MAX_EVENT_BYTES + 1)
        if len(line) > MAX_EVENT_BYTES or not line.endswith(b"\n"):
            raise ValueError("Invalid export checkpoint record")
        return json.loads(line)

    @staticmethod
    def write(file, event):
        line = (canonical(event) + "\n").encode("utf-8")
        if len(line) > MAX_EVENT_BYTES:
            raise ValueError("Oversized export checkpoint record")
        file.write(line)
        file.flush()
        os.fsync(file.fileno())

    def accept(self, event):
        if self.complete or not isinstance(event, dict):
            raise ValueError("Invalid source stream")
        if set(event) == {"meta"} and self.metadata is None:
            if event["meta"]["source"] != self.header["source"]:
                raise ValueError("Source descriptor changed during conversion")
            self.metadata = event["meta"]
        elif set(event) == {"table", "columns", "source_types"} and self.current is None and self.metadata is not None:
            name, columns, types = event["table"], event["columns"], event["source_types"]
            if name in self.tables:
                raise ValueError("Repeated source projection")
            key = projection_key(name)
            if (not columns or len(columns) != len(set(columns)) or len(columns) != len(types)
                    or any(not isinstance(column, str) or not IDENTIFIER.fullmatch(column) for column in columns)
                    or (key is not None and key not in columns)):
                raise ValueError("Invalid source columns")
            self.tables[name] = Projection(columns, types, key)
            self.current = name
        elif set(event) == {"rows", "sha256"} and self.current is not None:
            self.accept_batch(event["rows"], event["sha256"])
        elif set(event) == {"end_table", "count", "batches", "chain"} and event["end_table"] == self.current and self.current is not None:
            table = self.tables[self.current]
            if (event["count"], event["batches"], event["chain"]) != (table.count, table.batches, table.chain):
                raise ValueError("Source projection checkpoint mismatch")
            table.done = True
            self.current = None
        elif event == {"complete": True}:
            expected = set(PROJECTION_KEYS) | {"_verify_top"} | {f"_verify_factory_{cid}" for cid in self.customers}
            if self.current is not None or set(self.tables) != expected or not all(t.done for t in self.tables.values()):
                raise ValueError("Incomplete audited SQL export")
            self.complete = True
        else:
            raise ValueError("Unexpected source stream record")

    def accept_batch(self, rows, expected_digest):
        table = self.tables[self.current]
        if (not isinstance(rows, list) or not 1 <= len(rows) <= PAGE_SIZE
                or (table.key is None and table.batches)):
            raise ValueError("Invalid source batch length")
        if batch_digest(rows) != expected_digest:
            raise ValueError("Source batch SHA-256 mismatch")
        key_index = table.columns.index(table.key) if table.key else None
        for row in rows:
            for value, kind in zip(row, table.types, strict=True):
                self.validate_value(value, kind)
            if key_index is not None:
                key = row[key_index]
                if type(key) is not int or (table.last_key is not None and key <= table.last_key):
                    raise ValueError("Source pagination key is not strictly increasing")
                table.last_key = key
            if self.current == ORDERS:
                self.customers.add(row[table.columns.index("customer_id")])
            hash_row(table.full_digest, row)
        table.count += len(rows)
        table.batches += 1
        table.chain = extend_chain(table.chain, expected_digest)

    def append(self, file, event):
        self.accept(event)
        self.write(file, event)

    def resume(self):
        return {"tables": {name: table.cursor() for name, table in self.tables.items()},
                "customers": sorted(self.customers)}

    def progress(self):
        return {"complete": self.complete, "current_projection": self.current,
                "projections": {name: {"rows": table.count, "batches": table.batches,
                                        "resume_after": table.last_key, "complete": table.done}
                                for name, table in self.tables.items()}}

    def replay(self):
        """Supply the final importer with the rechecked full-table checksums."""
        if not self.complete:
            raise ValueError("Incomplete audited SQL export")
        with self.path.open("rb") as file:
            self.read_line(file)
            for line in file:
                event = json.loads(line)
                if "end_table" in event:
                    table = self.tables[event["end_table"]]
                    event["sha256"] = table.full_digest.hexdigest()
                yield canonical(event)
