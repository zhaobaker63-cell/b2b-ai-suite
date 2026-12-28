"""Lossless product documents, field diffs and one-writer filesystem transactions."""
from __future__ import annotations
import copy
import hashlib
import json
import os
import re
import tempfile
from contextlib import contextmanager
from pathlib import Path
import yaml


class ProductDocument(dict):
    """Dictionary-compatible V1 document; Markdown is kept outside YAML keys."""
    def __init__(self, data=None, body=""):
        super().__init__(data or {})
        self.body = body


class UniqueLoader(getattr(yaml, 'CSafeLoader', yaml.SafeLoader)):
    pass


def _mapping(loader, node, deep=False):
    result = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in result:
            raise ValueError("Duplicate YAML field; refusing a lossy read")
        result[key] = loader.construct_object(value_node, deep=deep)
    return result


UniqueLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping)


def parse_text(raw):
    raw = raw.removeprefix("\ufeff")
    match = re.fullmatch(r"---[ \t]*\r?\n(.*?)^---[ \t]*(?:\r?\n|$)(.*)", raw, re.M | re.S)
    if not match:
        raise ValueError("product.md requires closed YAML front matter")
    data = yaml.load(match[1], Loader=UniqueLoader)
    if not isinstance(data, dict):
        raise ValueError("Front matter must be an object")
    return ProductDocument(data, match[2])


def read_document(path):
    with Path(path).open(encoding="utf-8", newline="") as stream:
        return parse_text(stream.read())


def render_document(data):
    header = yaml.dump(copy.deepcopy(dict(data)), Dumper=getattr(yaml, "CSafeDumper", yaml.SafeDumper), allow_unicode=True, sort_keys=False)
    return "---\n" + header + "---\n" + getattr(data, "body", "")


def export_document(path):
    doc = read_document(path)
    return {"frontmatter": copy.deepcopy(dict(doc)), "body": doc.body}


def field_diff(before, after, prefix=""):
    changes = []
    for key in sorted(set(before) | set(after)):
        path = prefix + str(key)
        if key not in before or key not in after:
            changes.append({"field": path, "before_present": key in before, "after_present": key in after,
                            "before": before.get(key), "after": after.get(key)})
        elif isinstance(before[key], dict) and isinstance(after[key], dict):
            changes.extend(field_diff(before[key], after[key], path + "."))
        elif before[key] != after[key] or type(before[key]) != type(after[key]):
            changes.append({"field": path, "before": before[key], "after": after[key]})
    if not prefix and getattr(before, "body", "") != getattr(after, "body", ""):
        changes.append({"field": "$markdown", "before": getattr(before, "body", ""),
                        "after": getattr(after, "body", "")})
    return changes


def digest(path):
    path = Path(path)
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


def atomic_bytes(path, content):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def atomic_json(path, value):
    atomic_bytes(path, (json.dumps(value, ensure_ascii=False, indent=2, default=str) + "\n").encode("utf-8"))


@contextmanager
def writer_lock(root):
    lock = Path(root) / "_Staging" / "writer.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        raise RuntimeError("Another writer or an interrupted transaction owns writer.lock") from None
    try:
        os.write(fd, str(os.getpid()).encode())
        yield
    finally:
        os.close(fd)
        lock.unlink()


def safe_child(parent, name):
    name = str(name)
    if not name or name in {".", ".."} or any(x in name for x in '<>:"/\\|?*') or name.endswith((" ", ".")):
        raise ValueError("Invalid product path component")
    path = (Path(parent) / name).resolve()
    if path.parent != Path(parent).resolve():
        raise ValueError("Product path escaped root")
    return path
