"""Execution attempts are separate from successful financial snapshots."""
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo


def utc(value):
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def record_attempt(root: Path, component: str, status: str, *, started_at: str,
                   failure_code: str = "", now: datetime | None = None,
                   monitor_heartbeat: dict | None = None) -> None:
    if component not in {"scanner", "monitor"} or status not in {"RUNNING", "SUCCEEDED", "FAILED"}:
        raise ValueError("Invalid runtime attempt")
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"{component}.json"
    temporary = path.with_suffix(f".{os.getpid()}.tmp")
    moment = now or datetime.now(timezone.utc)
    record = {"schema_version": 1, "component": component, "status": status,
              "started_at": started_at, "updated_at": moment.isoformat(), "failure_code": failure_code}
    if component == "monitor":
        previous = read_status(path)
        failed_at = strict_utc(previous.get("monitor_failure_at"))
        if previous.get("status") == "FAILED":
            failed_at = strict_utc(previous.get("updated_at")) or failed_at
        if status == "FAILED":
            failed_at = moment
        elif status == "SUCCEEDED":
            record["monitor_heartbeat_sha256"] = monitor_heartbeat_fingerprint(monitor_heartbeat)
            outcome = monitor_completion_status(record, monitor_heartbeat, moment)
            # Do not erase a failure when a later wrapper finishes without
            # fresh, matching and healthy worker evidence.
            if outcome == "SUCCEEDED" and (failed_at is None or
                    strict_utc(started_at) >= failed_at):
                failed_at = None
            else:
                failed_at = failed_at or moment
        if failed_at is not None:
            record["monitor_failure_at"] = failed_at.isoformat()
    with temporary.open("w", encoding="utf-8") as stream:
        json.dump(record, stream, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)
    if hasattr(os, "O_DIRECTORY"):
        descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def read_status(path: Path) -> dict:
    try:
        if path.stat().st_size > 128 * 1024:
            raise ValueError("Runtime status too large")
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            raise ValueError("Invalid runtime status")
        return value
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return {"status": "UNREADABLE"}


def latest_expected_scan(now: datetime) -> datetime:
    from app.scan_trigger import (DEFAULT_WEEKDAY_SCAN_TIMES, DEFAULT_SATURDAY_SCAN_TIMES,
                                  DEFAULT_SUNDAY_SCAN_TIMES, NEW_YORK_TZ)
    local = now.astimezone(NEW_YORK_TZ)
    slots = []
    for offset in range(3):
        day = local.date() - timedelta(days=offset)
        times = (DEFAULT_WEEKDAY_SCAN_TIMES if day.weekday() < 5 else
                 DEFAULT_SATURDAY_SCAN_TIMES if day.weekday() == 5 else DEFAULT_SUNDAY_SCAN_TIMES)
        for hhmm in times:
            slot = datetime.fromisoformat(f"{day.isoformat()}T{hhmm}").replace(tzinfo=NEW_YORK_TZ)
            # Normal scans complete well within 20 minutes; a live attempt is
            # separately allowed its existing 50-minute systemd deadline.
            if slot.astimezone(timezone.utc) <= now - timedelta(minutes=20):
                slots.append(slot.astimezone(timezone.utc))
    return max(slots)


# The deployed monitor process is scheduled on NY weekdays 09:35–16:05
# (including holidays/early closes); this health check does not declare the
# exchange open or modify the entry calendar.
MONITOR_NY = ZoneInfo("America/New_York")
MONITOR_GRACE = timedelta(minutes=10)  # bounded 360s writer queue + minute ticks
MONITOR_RUNTIME_DEADLINE = timedelta(seconds=3000)  # systemd service deadline


def strict_utc(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.astimezone(timezone.utc) if parsed.tzinfo else None
    except (TypeError, ValueError):
        return None


def monitor_heartbeat_fingerprint(heartbeat):
    """Bind the attempt to the precise, already observed worker heartbeat.

    Store only a digest of the canonical JSON, never the position details.
    A legacy or malformed heartbeat cannot certify a new completion.
    """
    if not isinstance(heartbeat, dict):
        return None
    run_id = heartbeat.get("run_id")
    status = heartbeat.get("status")
    if (not isinstance(run_id, str) or not run_id.strip()
            or strict_utc(heartbeat.get("timestamp")) is None
            or not isinstance(status, str) or status not in {"MONITOR_OK", "MONITOR_DEGRADED"}
            or any(type(heartbeat.get(key)) is not int or heartbeat[key] < 0
                   for key in ("positions_failed", "event_count"))):
        return None
    try:
        data = json.dumps(heartbeat, sort_keys=True, separators=(",", ":"), allow_nan=False)
        return hashlib.sha256(data.encode("utf-8")).hexdigest()
    except (TypeError, ValueError, UnicodeError):
        return None


def monitor_completion_status(source, heartbeat, now):
    """Validate the exact worker evidence at attempt completion."""
    start = strict_utc(source.get("started_at"))
    update = strict_utc(source.get("updated_at"))
    beat = strict_utc(heartbeat.get("timestamp")) if isinstance(heartbeat, dict) else None
    digest = monitor_heartbeat_fingerprint(heartbeat)
    if (start is None or update is None or beat is None or not start <= update <= now
            or not start - timedelta(seconds=1) <= beat <= update or digest is None
            or source.get("monitor_heartbeat_sha256") != digest):
        return "UNREADABLE"
    # A newly written SUCCEEDED envelope cannot rejuvenate a heartbeat
    # obtained long before the actual completion.
    if update - beat > MONITOR_GRACE:
        return "MISSED_SCHEDULE"
    if heartbeat.get("status") == "MONITOR_DEGRADED" or heartbeat["positions_failed"] > 0:
        return "DEGRADED"
    return "SUCCEEDED"


def read_monitor_inputs(attempt_path: Path, heartbeat_path: Path):
    """Avoid pairing the previous completion with a new running heartbeat.

    The files are individually atomic. Bound the read to two attempts and
    fail closed if the attempt changes during both observations.
    """
    for _ in range(2):
        source = read_status(attempt_path)
        heartbeat = read_status(heartbeat_path)
        if source == read_status(attempt_path):
            return source, heartbeat
    return {"status": "UNREADABLE"}, {}


def monitor_runtime_status(source, heartbeat, now, *, recovery_after=None):
    """Require a fresh, exactly bound completed attempt; no trade required.

    A real adverse terminal outcome persists outside the schedule. A delayed
    maintenance tick may recognize an authenticated recovery after an incident
    even outside the schedule; merely aging out of the session is not recovery.
    """
    observed = now.astimezone(timezone.utc)
    local = observed.astimezone(MONITOR_NY)
    opening = datetime.combine(local.date(), time(9, 35), tzinfo=MONITOR_NY)
    due = local.weekday() < 5 and opening <= local < datetime.combine(
        local.date(), time(16, 6), tzinfo=MONITOR_NY)
    initial_grace = due and local - opening < MONITOR_GRACE
    raw_status = source.get("status", "NOT_OBSERVED")
    if not isinstance(raw_status, str) or raw_status not in {
            "RUNNING", "SUCCEEDED", "FAILED", "NOT_OBSERVED"}:
        return "UNREADABLE"
    if raw_status == "NOT_OBSERVED":
        return ("GRACE" if initial_grace else "MISSED_SCHEDULE") if due else "NOT_DUE"
    start, update = strict_utc(source.get("started_at")), strict_utc(source.get("updated_at"))
    if start is None or update is None or not start <= update <= observed:
        return "UNREADABLE"
    failure_at = strict_utc(source.get("monitor_failure_at"))
    if raw_status == "FAILED":
        return "FAILED"
    if raw_status == "RUNNING":
        if observed - start > MONITOR_RUNTIME_DEADLINE:
            return "STALE_RUNNING"
        return "RECOVERY_PENDING" if failure_at is not None else "RUNNING"

    incident_seen = strict_utc(recovery_after)
    # A healthy-wrapper legacy record from a prior session is not current
    # evidence; avoid declaring a new fault solely because the monitor is
    # not scheduled. A known failure/incident can never use this exception.
    if (not due and observed - update > MONITOR_GRACE and failure_at is None
            and incident_seen is None and "monitor_heartbeat_sha256" not in source):
        return "NOT_DUE"
    completion = monitor_completion_status(source, heartbeat, observed)
    if completion != "SUCCEEDED":
        return completion
    if failure_at is not None:
        return "RECOVERY_PENDING"
    beat = strict_utc(heartbeat["timestamp"])
    if incident_seen is not None and (
            update <= incident_seen or beat < incident_seen - timedelta(seconds=1)):
        return "RECOVERY_PENDING"
    if due:
        if update < opening or observed - beat > MONITOR_GRACE:
            return "GRACE" if initial_grace and incident_seen is None else "MISSED_SCHEDULE"
        return "SUCCEEDED"
    if observed - beat <= MONITOR_GRACE or (
            incident_seen is not None and update > incident_seen
            and beat >= incident_seen - timedelta(seconds=1)):
        return "SUCCEEDED"
    return "NOT_DUE"


def merge_runtime_health(dashboard: dict, *, now: datetime | None = None) -> None:
    if os.getenv("MARKET_LENS_HOST_MONITOR_ENABLED", "false").lower() != "true":
        return
    observed = now or datetime.now(timezone.utc)
    observed = observed.replace(tzinfo=timezone.utc) if observed.tzinfo is None else observed.astimezone(timezone.utc)
    root = Path(os.getenv("MARKET_LENS_HOST_STATUS_DIR", "/app/runtime/health"))
    health = dashboard.setdefault("system_health", {})
    previous_notes = list(health.get("notes") or [])
    notes = [n for n in previous_notes if not str(n).startswith("Host runtime:")]
    components = {}
    for component in ("scanner", "monitor"):
        if component == "monitor":
            heartbeat_path = Path(os.getenv("MARKET_LENS_MONITOR_HEARTBEAT_PATH")
                                  or root.parent / "monitor/latest_status.json")
            source, heartbeat = read_monitor_inputs(root / "monitor.json", heartbeat_path)
        else:
            source = read_status(root / "scanner.json")
        status = source.get("status", "NOT_OBSERVED")
        if not isinstance(status, str) or status not in {
                "RUNNING", "SUCCEEDED", "FAILED", "NOT_OBSERVED", "UNREADABLE"}:
            status = "UNREADABLE"
        raw_status = status
        stamp = utc(source.get("started_at"))
        if component == "monitor":
            guard_state = read_status(root.parent / "maintenance/operational-guards/last.json")
            status = monitor_runtime_status(source, heartbeat, observed,
                                            recovery_after=guard_state.get("monitor_incident_since"))
        elif status == "RUNNING" and (stamp is None or (observed - stamp).total_seconds() > 3000):
            status = "STALE_RUNNING"
        if component == "scanner" and status not in {"FAILED", "RUNNING", "STALE_RUNNING", "UNREADABLE"}:
            last_success = utc(health.get("latest_scan_at"))
            if last_success is not None and last_success > observed:
                status = "UNREADABLE"
            elif last_success is None or last_success < latest_expected_scan(observed):
                status = "MISSED_SCHEDULE"
        if component == "monitor" and status in {"RUNNING", "GRACE", "NOT_DUE", "RECOVERY_PENDING"}:
            incidents = guard_state.get("incidents")
            previous = (health.get("runtime_components") or {}).get("monitor", {})
            if (status == "RECOVERY_PENDING" or strict_utc(guard_state.get("monitor_incident_since")) is not None
                    or (isinstance(incidents, dict) and incidents.get("monitor") is True)
                    or previous.get("status") in {"FAILED", "STALE_RUNNING", "MISSED_SCHEDULE",
                                                  "UNREADABLE", "DEGRADED"}
                    or previous.get("recovery_pending") is True):
                notes.append("Host runtime: MONITOR recovery not yet confirmed.")
                recovery_pending = True
            else:
                recovery_pending = False
        else:
            recovery_pending = False
        code = str(source.get("failure_code") or "")
        components[component] = {"status": status, "last_attempt_status": raw_status,
                                 "failure_code": code,
                                 "recovery_pending": recovery_pending,
                                 "started_at": source.get("started_at"), "updated_at": source.get("updated_at")}
        if status in {"FAILED", "STALE_RUNNING", "MISSED_SCHEDULE", "UNREADABLE", "DEGRADED"}:
            notes.append(f"Host runtime: {component.upper()} {status}" + (f" ({code})." if code else "."))
    health["runtime_components"] = components
    health["notes"] = notes
    if notes and health.get("status", "ok") == "ok":
        health["status"] = "attention"
    elif not notes and previous_notes and health.get("status") == "attention":
        health["status"] = "ok"

