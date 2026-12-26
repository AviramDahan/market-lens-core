"""Host-only checks and online setup-history backup; never a portfolio writer."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile

from . import cold_backups as cold
from .github_archive import GitHubArchive
from .notify_ops import env_value, send_runtime_alert
from .schedule import NY, scanner_slots
from .sqlite_persistence import snapshot
from app.runtime_health import monitor_runtime_status, read_monitor_inputs, strict_utc

STATE = Path("/home/trader/market-lens-runtime-state")
LIVE = Path("/home/trader/market-lens-runtime")
GIB = 1024**3
RESERVE = 12 * GIB
MEMBER = "agent_results/setup_database_backups/setups.sqlite"


def read(path, default):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return default


def persist_backup(db, spool, *, now, store):
    """Reuse a frozen artifact or its receipt after an interrupted upload."""
    size = db.stat().st_size
    if size > GIB or shutil.disk_usage(db.parent).free < RESERVE + 3 * size:
        raise ValueError("Setup backup exceeds size or disk headroom budget")
    bundle = spool / "setup-database.tar.gz"
    pointer = spool / (bundle.name + ".archive.json")
    if bundle.exists():
        receipt = cold.offload_file(spool, bundle, store, now=now)
    elif pointer.exists():
        receipt = read(pointer, None)
    else:
        with tempfile.TemporaryDirectory(dir=spool) as directory:
            source = Path(directory) / "setups.sqlite"
            info = snapshot(db, source)
            temporary = Path(directory) / bundle.name
            with tarfile.open(temporary, "x:gz", compresslevel=3) as archive:
                archive.add(source, arcname=MEMBER, recursive=False)
            cold.atomic_json(spool / "snapshot.json",
                             {"sha256": info["sha256"], "table_counts": info["table_counts"],
                              "captured_at": now.isoformat()})
            temporary.replace(bundle)
            cold.sync_directory(spool)
        receipt = cold.offload_file(spool, bundle, store, now=now)
    info = read(spool / "snapshot.json", None)
    with tempfile.TemporaryDirectory(dir=spool) as directory:
        restored = Path(directory) / bundle.name
        cold.restore_receipt(receipt, restored, store)
        with tarfile.open(restored, "r:gz") as archive:
            digest = hashlib.sha256()
            with archive.extractfile(MEMBER) as stream:
                for block in iter(lambda: stream.read(1024**2), b""):
                    digest.update(block)
            if digest.hexdigest() != info["sha256"]:
                raise ValueError("Restored setup database does not match snapshot")
    return {**info, "receipt": receipt}


def scan_health(now, slots):
    # Allow the existing scheduler's coalescing, queueing and bounded retries.
    expected = [(key, at) for key, at in scanner_slots(now, 1440)
                if (now - at).total_seconds() >= 85 * 60]
    if not expected:
        return None
    _, due = expected[-1]
    # COMPLETE is only written after run_runtime exits successfully after saving.
    return any(row.get("status") == "COMPLETE" and row.get("scheduled_at")
               and due <= datetime.fromisoformat(row["scheduled_at"]) <= now
               for row in slots.values())


def operational_floor(db_bytes, tracker_bytes):
    # Daily SQLite snapshots and staged portfolio checkpoints share the filesystem.
    try:
        reserve = int(float(env_value("MARKET_LENS_ARCHIVE_MIN_FREE_GIB") or 12) * GIB)
    except (ValueError, OverflowError):
        reserve = RESERVE
    checkpoint = max(reserve, RESERVE) + 6 * tracker_bytes + 384 * 1024**2
    return max(RESERVE + 3 * db_bytes, checkpoint)


def disk_forecast(samples, now, free, floor=RESERVE):
    mature = [sample for sample in samples
              if now - datetime.fromisoformat(sample["at"]) >= timedelta(hours=24)]
    if not mature:
        return None
    first = mature[0]
    days = (now - datetime.fromisoformat(first["at"])).total_seconds() / 86400
    rate = (first["free"] - free) / days
    return round(max(0, free - floor) / rate, 2) if rate > 0 else None


def incident(record, key, healthy, failure, recovery=None, *, alert=send_runtime_alert):
    if healthy is None:
        return
    if not healthy and not record.get(key):
        if alert("maintenance", failure) in {"sent", "duplicate"}:
            record[key] = True
    elif healthy and record.get(key):
        if recovery is None or alert("maintenance", recovery) in {"sent", "duplicate"}:
            record[key] = False


def inspect_operations(*, state=STATE, now=None, store=None, alert=send_runtime_alert):
    fixed_now = now
    now = fixed_now if fixed_now is not None else datetime.now(timezone.utc)
    directory = state / "maintenance" / "operational-guards"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    db = state / "web-data" / "setups.sqlite"
    path = directory / "last.json"
    record = read(path, {})
    incidents = record.setdefault("incidents", {})
    record["checked_at"] = now.isoformat()
    free = shutil.disk_usage(state).free
    samples = [s for s in record.get("samples", [])
               if now - datetime.fromisoformat(s["at"]) <= timedelta(days=7)]
    if not samples or now - datetime.fromisoformat(samples[-1]["at"]) >= timedelta(hours=6):
        measured = {}
        for name, root in (("setup_db", db.parent), ("results", LIVE / "agent_results"),
                           ("scanner_staging", state / "scanner-staging")):
            try:
                measured[name] = int(subprocess.check_output(
                    ["du", "-sb", "--", str(root)], text=True, stderr=subprocess.DEVNULL,
                    timeout=8).split()[0])
            except (OSError, subprocess.SubprocessError, ValueError, IndexError):
                measured[name] = None
        samples.append({"at": now.isoformat(), "free": free, "bytes_by_area": measured})
    record["samples"] = samples
    tracker = LIVE / "agent_tracker/market_lens_agent_portfolio_budget_100k.xlsx"
    floor = operational_floor(db.stat().st_size if db.is_file() else 0,
                              tracker.stat().st_size if tracker.is_file() else 0)
    forecast = disk_forecast(samples, now, free, floor)
    record.update(free_bytes=free, operational_floor_bytes=floor, days_to_reserve=forecast)
    has_history = any(now - datetime.fromisoformat(s["at"]) >= timedelta(hours=24) for s in samples)
    disk_healthy = (forecast is None or forecast > 7) if has_history else None
    if free < floor + GIB:
        disk_healthy = False
    elif incidents.get("disk") and free < floor + 2 * GIB:
        disk_healthy = None  # avoid rearming after a small transient disk recovery
    incident(incidents, "disk", disk_healthy, "DISK_RESERVE_FORECAST", alert=alert)
    # Run freshness independently of /health and independently of scanner processes.
    try:
        health = scan_health(now, read(state / "schedule/scanner.json", {"slots": {}})["slots"])
    except (OSError, ValueError, KeyError, TypeError):
        health = False
    record["scheduled_persistence_ok"] = health
    incident(incidents, "scan", health, "SCAN_PERSISTENCE_STALE",
             "SCAN_PERSISTENCE_RECOVERED", alert=alert)
    monitor_attempt, heartbeat = read_monitor_inputs(state / "health/monitor.json",
                                                      state / "monitor/latest_status.json")
    # The monitor may finish during the disk/scanner checks or coherent read.
    # Compare its evidence to the observation time, not maintenance start.
    monitor_observed_at = fixed_now if fixed_now is not None else datetime.now(timezone.utc)
    monitor_status = monitor_runtime_status(monitor_attempt, heartbeat, monitor_observed_at,
                                            recovery_after=record.get("monitor_incident_since"))
    monitor_healthy = (True if monitor_status == "SUCCEEDED" else False if monitor_status in
                       {"FAILED", "STALE_RUNNING", "MISSED_SCHEDULE", "UNREADABLE", "DEGRADED",
                        "RECOVERY_PENDING"} else None)
    record["scheduled_monitor_status"] = monitor_status
    record["scheduled_monitor_ok"] = monitor_healthy
    if monitor_healthy is False and strict_utc(record.get("monitor_incident_since")) is None:
        record["monitor_incident_since"] = monitor_observed_at.isoformat()
    incident(incidents, "monitor", monitor_healthy, "MONITOR_PERSISTENCE_STALE",
             "MONITOR_PERSISTENCE_RECOVERED", alert=alert)
    if monitor_healthy is True and not incidents.get("monitor"):
        record.pop("monitor_incident_since", None)
    cold.atomic_json(path, record)
    backup = record.get("setup_backup")
    local = now.astimezone(NY)
    outside = local.weekday() >= 5 or not (9 <= local.hour < 17)
    if outside and (not backup or datetime.fromisoformat(backup["captured_at"]).date() < now.date()):
        # A fixed pending slot prevents repeated freezes from creating duplicate uploads.
        spool = directory / "pending"
        spool.mkdir(exist_ok=True, mode=0o700)
        try:
            pointer = spool / "setup-database.tar.gz.archive.json"
            if backup and pointer.exists() and not (spool / "setup-database.tar.gz").exists():
                if read(pointer, None) == backup["receipt"]:
                    pointer.unlink()
                    (spool / "snapshot.json").unlink(missing_ok=True)
            archive = store or GitHubArchive(env_value("MARKET_LENS_ARCHIVE_REPOSITORY"),
                                            env_value("MARKET_LENS_ARCHIVE_TOKEN"))
            backup = persist_backup(db, spool, now=now, store=archive)
            record["setup_backup"] = backup
            record.pop("backup_error", None)
            cold.atomic_json(path, record)
            # Only metadata from a verified backup remains in this spool.
            for name in ("snapshot.json", "setup-database.tar.gz.archive.json"):
                (spool / name).unlink(missing_ok=True)
        except Exception as exc:
            record["backup_error"] = type(exc).__name__
    fresh = backup and now - datetime.fromisoformat(backup["captured_at"]) <= timedelta(hours=36)
    incident(incidents, "backup", bool(fresh), "SQLITE_BACKUP_STALE", alert=alert)
    cold.atomic_json(path, record)
    return {key: record.get(key) for key in
            ("scheduled_persistence_ok", "scheduled_monitor_status", "scheduled_monitor_ok",
             "free_bytes", "days_to_reserve", "backup_error", "incidents")} | {
                "sqlite_backup_verified_at": backup["receipt"]["verified_at"] if backup else None}
