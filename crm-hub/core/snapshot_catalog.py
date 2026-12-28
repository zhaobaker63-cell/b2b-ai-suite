"""Immutable local snapshot manifests and persistent, task-scoped query pins.

SQL safety and business validation belong to the query/sync layer.  This catalog
only publishes validated descriptors; it never connects to a database or deletes
old snapshots.  Reader processes need write access to ``tasks`` only.
"""
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
from time import monotonic, sleep
from uuid import uuid4


class CatalogError(RuntimeError):
    """A snapshot or task cannot be safely resolved."""


_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")
_COPY = re.compile(r"CRM_AI_Copy_[0-9a-f]{32}\Z")
_REQUIRED = ("snapshot_id", "database", "business_rule_version", "mapping_version",
             "data_cutoff", "database_version", "snapshot_fingerprint",
             "evidence_path", "bindings_path")


def _identifier(value):
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ValueError("Invalid snapshot/task identifier")
    return value


@contextmanager
def _file_lock(path, *, wait_seconds=0):
    """OS lock: process crashes release it, without trusting a stale PID file."""
    with Path(path).open("a+b") as handle:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
        handle.seek(0)
        deadline = monotonic() + wait_seconds
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise CatalogError("Snapshot catalog operation is already running") from exc
                sleep(min(0.02, remaining))
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _read(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CatalogError("Missing or invalid snapshot catalog record") from exc
    if not isinstance(value, dict):
        raise CatalogError("Invalid snapshot catalog record")
    return value


def _write(path, value, *, exclusive=False):
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False,
                         separators=(",", ":")) + "\n"
    if exclusive:
        with path.open("x", encoding="utf-8", newline="\n") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        return
    temp = path.with_name("." + uuid4().hex + ".tmp")
    try:
        with temp.open("x", encoding="utf-8", newline="\n") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    finally:
        if temp.exists():
            temp.unlink()  # Only our own unpublished temporary pointer.


def _descriptor(value, allow_database=None):
    if not isinstance(value, dict) or any(key not in value for key in _REQUIRED):
        raise ValueError("Snapshot descriptor is missing required metadata")
    result = json.loads(json.dumps(value, allow_nan=False))
    _identifier(result["snapshot_id"])
    database = result["database"]
    if allow_database is None:
        def allow_database(name):
            if isinstance(name, str) and _COPY.fullmatch(name):
                return True
            from localdb import LEGACY_TARGET
            return name == LEGACY_TARGET
    if not allow_database(database):
        raise ValueError("Only the audited local database or generated copies are allowed")
    for key in _REQUIRED:
        if key != "data_cutoff" and (not isinstance(result[key], str) or not result[key]):
            raise ValueError("Snapshot descriptor metadata must be non-empty strings")
    if result["data_cutoff"] is not None and not isinstance(result["data_cutoff"], str):
        raise ValueError("data_cutoff must be a known timestamp or null")
    if "task_id" in result or "pinned_at" in result:
        raise ValueError("Task metadata cannot be stored in a snapshot descriptor")
    return result


class SnapshotCatalog:
    def __init__(self, root, *, allow_database=None):
        self.root = Path(root).resolve()
        self.allow_database = allow_database
        self.manifests = self.root / "manifests"
        self.tasks = self.root / "tasks"
        self.manifests.mkdir(parents=True, exist_ok=True)
        self.tasks.mkdir(parents=True, exist_ok=True)

    def descriptor(self, value):
        return _descriptor(value, self.allow_database)

    def _manifest(self, snapshot_id):
        return self.manifests / (_identifier(snapshot_id) + ".json")

    def _register(self, descriptor):
        path = self._manifest(descriptor["snapshot_id"])
        if path.exists():
            if _read(path) != descriptor:
                raise CatalogError("Snapshot identifier already has an immutable manifest")
        else:
            _write(path, descriptor, exclusive=True)

    def active(self):
        pointer = _read(self.root / "active.json")
        descriptor = self.descriptor(_read(self._manifest(pointer.get("snapshot_id"))))
        return descriptor

    def bootstrap(self, descriptor):
        """Initialize once; never replace an active snapshot on process startup."""
        descriptor = self.descriptor(descriptor)
        with _file_lock(self.root / "catalog.lock"):
            existing = self._manifest(descriptor["snapshot_id"])
            if existing.exists() and _read(existing) != descriptor:
                raise CatalogError("Snapshot identifier already has an immutable manifest")
            if (self.root / "active.json").exists():
                return self.active()
            self._register(descriptor)
            _write(self.root / "active.json", {"snapshot_id": descriptor["snapshot_id"],
                                               "published": [descriptor["snapshot_id"]]})
            return descriptor

    def publish(self, descriptor, validator=None, *, expected_active=None):
        """Atomically activate a validated snapshot, retaining every old manifest.

        Pass a validator returning True, or a validation_status=PASS descriptor
        produced by the trusted sync validator.  Validation failures leave the
        active pointer untouched.  The catalog itself cannot certify SQL rights.
        """
        descriptor = self.descriptor(descriptor)
        if validator is not None:
            if validator(dict(descriptor)) is not True:
                raise CatalogError("Snapshot validation did not pass")
        elif descriptor.get("validation_status") != "PASS":
            raise CatalogError("Snapshot must pass validation before publication")
        with _file_lock(self.root / "catalog.lock"):
            active_path = self.root / "active.json"
            previous = _read(active_path) if active_path.exists() else {}
            if expected_active is not None and previous.get("snapshot_id") != expected_active:
                raise CatalogError("The active snapshot changed during validation")
            self._register(descriptor)
            published = previous.get("published", [previous["snapshot_id"]] if previous else [])
            published = list(dict.fromkeys([*published, descriptor["snapshot_id"]]))
            _write(active_path, {"snapshot_id": descriptor["snapshot_id"], "published": published})
        return descriptor

    def pin(self, task_id=None):
        """Persist a task's exact data/rule/mapping version for subsequent calls."""
        task_id = _identifier(task_id or uuid4().hex)
        path = self.tasks / (task_id + ".json")
        if path.exists():
            return self.get_context(task_id)
        # This lock must remain under tasks: the reader cannot write catalog root.
        with _file_lock(self.tasks / "pin.lock", wait_seconds=1):
            if not path.exists():
                current = self.active()
                _write(path, {"task_id": task_id, "snapshot_id": current["snapshot_id"],
                              "pinned_at": datetime.now(timezone.utc).isoformat()})
        return self.get_context(task_id)

    def get_context(self, task_id):
        task_id = _identifier(task_id)
        task = _read(self.tasks / (task_id + ".json"))
        if task.get("task_id") != task_id:
            raise CatalogError("Task pin does not match its identifier")
        descriptor = self.descriptor(_read(self._manifest(task.get("snapshot_id"))))
        return dict(descriptor, task_id=task_id, pinned_at=task.get("pinned_at"))

    def snapshots(self):
        """Return immutable local descriptors for backup-set deduplication."""
        return [self.descriptor(_read(path)) for path in sorted(self.manifests.glob("*.json"))]

    def published_snapshots(self):
        """Only committed snapshots; failed pointer writes are not processed backups."""
        path = self.root / "active.json"
        if not path.exists():
            return []
        pointer = _read(path)
        ids = pointer.get("published", [pointer.get("snapshot_id")])
        return [self.descriptor(_read(self._manifest(value))) for value in ids]
