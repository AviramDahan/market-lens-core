"""Single-host write-ahead record for the monitor's configured file outbox.

The tracker writer lock is still required. Directory locking serializes cooperating
outbox producers and consumers; this is not a distributed two-file transaction.
Only READY may be claimed. A lost transport response needs manual reconciliation.
"""
from __future__ import annotations

import hashlib
import json
import os
import uuid
from contextlib import contextmanager
from pathlib import Path


class PendingNotification(RuntimeError):
    pass


def digest(path: Path) -> str:
    # The standalone host interpreter can predate hashlib.file_digest.
    value = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(chunk)
    return value.hexdigest()


@contextmanager
def _exclusive(path: Path):
    # The supported runtime is Linux. Do not silently use an unlocked fallback.
    import fcntl

    if not path.parent.exists():
        path.parent.mkdir(exist_ok=True)
        parent = os.open(path.parent.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        if path.is_symlink():
            raise PendingNotification("Unsafe monitor outbox path")
        yield directory
    finally:
        os.close(directory)


def _store(path: Path, payload: dict, directory: int, *, new: bool) -> None:
    data = json.dumps(payload, ensure_ascii=False, allow_nan=False,
                      separators=(",", ":")).encode()
    # Keep the previous writer's umask/ACL behavior. In Compose the worker
    # and the host checkpoint reader are different users; a 0600 tempfile
    # owned by the worker would make the staged batch unreadable to the host.
    temp = path.parent / f".monitor-{uuid.uuid4().hex}.tmp"
    stream = temp.open("xb")
    try:
        with stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if new:
            os.link(temp, path)  # never replace an outstanding delivery
        else:
            os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)
    os.fsync(directory)


def create(path: Path, payload: dict, *, tracker: Path, candidate: Path) -> None:
    """Reserve the event in an envelope older senders also refuse."""
    with _exclusive(path) as directory:
        if path.exists():
            raise PendingNotification("Monitor outbox occupied; reconcile it first")
        before, after = digest(tracker), digest(candidate)
        if (before == after or not payload.get("events") or "attempt_id" in payload
                or payload.get("tracker_before", before) != before
                or payload.get("tracker_after", after) != after):
            raise PendingNotification("Cannot bind this batch to a tracker transition")
        record = dict(payload, schema_version=2, delivery_state="PREPARED",
                      tracker_before=before, tracker_after=after)
        _store(path, record, directory, new=True)


def _read(path: Path) -> dict:
    record = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(record, dict) or not isinstance(record.get("events"), list) or not record["events"]:
        raise ValueError("Unsupported monitor notification outbox schema")
    return record


def _status(record, tracker):
    if (record.get("schema_version") != 2 or record.get("delivery_state") != "PREPARED"
            or "attempt_id" in record):
        return "REVIEW"
    actual = digest(tracker)
    if actual == record.get("tracker_before"):
        return "NOT_APPLIED"
    if actual == record.get("tracker_after"):
        return "SAVED_NOT_RELEASED"
    return "REVIEW"


def recovery_status(path: Path, tracker: Path) -> str:
    """A read-only check. Never imply that an existing READY or claimed record is new."""
    return _status(_read(path), tracker)


def release_saved(path: Path, tracker: Path) -> None:
    """Release only an exact saved candidate. No automatic recovery on restart."""
    with _exclusive(path) as directory:
        record = _read(path)
        if _status(record, tracker) != "SAVED_NOT_RELEASED":
            raise PendingNotification("Monitor commit not proven; manual reconciliation required")
        record.update(schema_version=1, delivery_state="READY")
        _store(path, record, directory, new=False)


def claim(path: Path) -> dict:
    """Durably fence the entire batch *before* the first transport call."""
    with _exclusive(path) as directory:
        record = _read(path)
        if (record.get("delivery_state") != "READY" or record.get("schema_version") != 1
                or "attempt_id" in record or not record.get("tracker_after")
                or not record.get("tracker_before")):
            raise PendingNotification("Unknown or uncertain monitor delivery; do not resend")
        record["attempt_id"] = uuid.uuid4().hex
        _store(path, dict(record, schema_version=2, delivery_state="IN_FLIGHT"), directory, new=False)
        return record


def acknowledge(path: Path, attempt_id: str) -> None:
    with _exclusive(path) as directory:
        current = _read(path)
        if (current.get("delivery_state") != "IN_FLIGHT" or not attempt_id
                or current.get("attempt_id") != attempt_id):
            raise PendingNotification("Not the claimed monitor batch")
        path.unlink()
        os.fsync(directory)
