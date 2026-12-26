from datetime import datetime, timedelta, timezone
import shutil
import sqlite3

from deploy.hetzner import operational_guards as ops
from test_cold_backups import Store


def test_daily_private_backup_restore_and_no_repeat(tmp_path, monkeypatch):
    db = tmp_path / "web-data" / "setups.sqlite"
    db.parent.mkdir()
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE saved_setups (id INTEGER)")
        conn.execute("INSERT INTO saved_setups VALUES (1)")
    usage = shutil.disk_usage(tmp_path)
    monkeypatch.setattr(ops.shutil, "disk_usage", lambda _: usage._replace(free=20 * ops.GIB))
    store = Store()
    alerts = []
    alert = lambda *args: alerts.append(args) or "sent"
    now = datetime(2026, 12, 5, 19, tzinfo=timezone.utc)
    first = ops.inspect_operations(state=tmp_path, now=now, store=store, alert=alert)
    second = ops.inspect_operations(state=tmp_path, now=now + timedelta(minutes=30), store=store, alert=alert)
    assert first["sqlite_backup_verified_at"] == second["sqlite_backup_verified_at"] == now.isoformat()
    record = ops.read(tmp_path / "maintenance/operational-guards/last.json", {})
    assert record["setup_backup"]["table_counts"]["saved_setups"] == 1
    assert record["setup_backup"]["receipt"]["remote_verified"]


def test_schedule_weekend_and_grace():
    saturday = datetime(2026, 12, 5, 22, tzinfo=timezone.utc)
    assert ops.scan_health(saturday, {}) is False
    slots = {"2026-12-05_11:00": {"status": "COMPLETE", "scheduled_at": "2026-12-05T16:00:00+00:00"}}
    assert ops.scan_health(saturday, slots) is True
    assert ops.scan_health(saturday + timedelta(hours=20), slots) is None


def test_incident_retries_then_recovers_once():
    calls = []
    results = iter(["failed", "sent", "sent"])
    def alert(*args):
        calls.append(args)
        return next(results)
    state = {}
    for healthy in (False, False, False, None, True, True):
        ops.incident(state, "scan", healthy, "fault", "recovered", alert=alert)
    assert [event for _, event in calls] == ["fault", "fault", "recovered"]


def test_disk_forecast():
    now = datetime(2026, 12, 5, 22, tzinfo=timezone.utc)
    samples = [{"at": (now-timedelta(days=2)).isoformat(), "free": 17*ops.GIB}]
    assert ops.disk_forecast(samples, now, 15*ops.GIB) == 3
    assert ops.disk_forecast(samples, now, 18*ops.GIB) is None


def test_forecast_uses_larger_working_budget(monkeypatch):
    monkeypatch.setattr(ops, "env_value", lambda _: "12")
    assert ops.operational_floor(ops.GIB // 2, 0) == 13.5 * ops.GIB
    assert ops.operational_floor(0, ops.GIB // 8) == 13.125 * ops.GIB
    monkeypatch.setattr(ops, "env_value", lambda _: "15")
    assert ops.operational_floor(0, 0) == 15.375 * ops.GIB


def test_low_space_without_forecast_alerts_once(tmp_path, monkeypatch):
    now = datetime(2026, 12, 7, 17, tzinfo=timezone.utc)
    usage = shutil.disk_usage(tmp_path)
    monkeypatch.setattr(ops.shutil, "disk_usage", lambda _: usage._replace(free=13 * ops.GIB))
    calls = []
    for _ in range(2):
        ops.inspect_operations(state=tmp_path, now=now, alert=lambda _, kind: calls.append(kind) or "sent")
    assert calls.count("DISK_RESERVE_FORECAST") == 1


def test_monitor_incident_latches_and_recovers_only_with_recent_success(tmp_path, monkeypatch):
    from app.runtime_health import record_attempt
    now = datetime(2026, 12, 7, 17, tzinfo=timezone.utc)
    usage = shutil.disk_usage(tmp_path)
    monkeypatch.setattr(ops.shutil, "disk_usage", lambda _: usage._replace(free=20*ops.GIB))
    events = []
    alert = lambda _, event: events.append(event) or "sent"
    assert ops.inspect_operations(state=tmp_path, now=now, alert=alert)["scheduled_monitor_ok"] is False
    ops.inspect_operations(state=tmp_path, now=now, alert=alert)
    record_attempt(tmp_path / "health", "monitor", "RUNNING", started_at=now.isoformat(), now=now)
    assert ops.inspect_operations(state=tmp_path, now=now, alert=alert)["scheduled_monitor_ok"] is None
    heartbeat = tmp_path / "monitor/latest_status.json"
    heartbeat.parent.mkdir()
    done = now + timedelta(seconds=2)
    evidence = {"status": "MONITOR_OK", "run_id": "monitor_fixture", "timestamp": done.isoformat(),
                "positions_failed": 0, "event_count": 0}
    ops.cold.atomic_json(heartbeat, evidence)
    record_attempt(tmp_path / "health", "monitor", "SUCCEEDED", started_at=now.isoformat(), now=done,
                   monitor_heartbeat=evidence)
    assert ops.inspect_operations(state=tmp_path, now=done, alert=alert)["scheduled_monitor_ok"] is True
    assert events.count("MONITOR_PERSISTENCE_STALE") == events.count("MONITOR_PERSISTENCE_RECOVERED") == 1


def test_maintenance_detects_last_minute_failure_and_late_out_of_session_recovery(tmp_path, monkeypatch):
    from app.runtime_health import record_attempt
    last_slot = datetime(2026, 12, 7, 21, 5, tzinfo=timezone.utc)
    monkeypatch.setattr(ops, "LIVE", tmp_path / "live")
    usage = shutil.disk_usage(tmp_path)
    monkeypatch.setattr(ops.shutil, "disk_usage", lambda _: usage._replace(free=20*ops.GIB))
    alerts = []
    alert = lambda _, event: alerts.append(event) or "sent"
    record_attempt(tmp_path/"health", "monitor", "FAILED", started_at=last_slot.isoformat(), now=last_slot)
    late_tick = last_slot+timedelta(minutes=1)
    result = ops.inspect_operations(state=tmp_path, now=late_tick, alert=alert)
    assert result["scheduled_monitor_status"] == "FAILED" and result["incidents"]["monitor"]
    retry = last_slot+timedelta(minutes=2)
    record_attempt(tmp_path/"health", "monitor", "RUNNING", started_at=retry.isoformat(), now=retry)
    assert ops.inspect_operations(state=tmp_path, now=retry, alert=alert)["scheduled_monitor_ok"] is False
    heartbeat = {"run_id":"monitor_retry","status":"MONITOR_OK","timestamp":retry.isoformat(),
                 "positions_failed":0,"event_count":0}
    (tmp_path/"monitor").mkdir()
    ops.cold.atomic_json(tmp_path/"monitor/latest_status.json", heartbeat)
    record_attempt(tmp_path/"health", "monitor", "SUCCEEDED", started_at=retry.isoformat(),
                   now=retry+timedelta(minutes=1), monitor_heartbeat=heartbeat)
    result = ops.inspect_operations(state=tmp_path, now=last_slot+timedelta(minutes=25), alert=alert)
    assert result["scheduled_monitor_ok"] is True and not result["incidents"]["monitor"]
    assert alerts.count("MONITOR_PERSISTENCE_STALE") == alerts.count("MONITOR_PERSISTENCE_RECOVERED") == 1
    record = ops.read(tmp_path/"maintenance/operational-guards/last.json", {})
    assert "monitor_incident_since" not in record


def test_monitor_observation_clock_follows_coherent_file_read(tmp_path, monkeypatch):
    from app.runtime_health import record_attempt
    start = datetime(2026, 12, 7, 17, 12, tzinfo=timezone.utc)
    current = start

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return current.astimezone(tz)

    monkeypatch.setattr(ops, "datetime", Clock)
    monkeypatch.setattr(ops, "LIVE", tmp_path / "live")
    usage = shutil.disk_usage(tmp_path)
    monkeypatch.setattr(ops.shutil, "disk_usage", lambda _: usage._replace(free=20*ops.GIB))
    read_inputs = ops.read_monitor_inputs
    (tmp_path / "monitor").mkdir()
    finished = start + timedelta(seconds=1)
    observed = start + timedelta(seconds=2)

    def complete_during_inspection(attempt_path, heartbeat_path):
        nonlocal current
        heartbeat = {"run_id": "monitor_concurrent", "status": "MONITOR_OK",
                     "timestamp": finished.isoformat(), "positions_failed": 0, "event_count": 0}
        ops.cold.atomic_json(heartbeat_path, heartbeat)
        record_attempt(attempt_path.parent, "monitor", "SUCCEEDED", started_at=start.isoformat(),
                       now=finished, monitor_heartbeat=heartbeat)
        result = read_inputs(attempt_path, heartbeat_path)
        current = observed
        return result

    monkeypatch.setattr(ops, "read_monitor_inputs", complete_during_inspection)
    alerts = []
    alert = lambda _, event: alerts.append(event) or "sent"
    result = ops.inspect_operations(state=tmp_path, alert=alert)
    assert result["scheduled_monitor_status"] == "SUCCEEDED"
    assert result["scheduled_monitor_ok"] is True
    assert "MONITOR_PERSISTENCE_STALE" not in alerts

    # Actual future evidence is still invalid, even with an exact digest.
    finished = observed + timedelta(seconds=1)
    result = ops.inspect_operations(state=tmp_path, alert=alert)
    assert result["scheduled_monitor_status"] == "UNREADABLE"
    assert result["scheduled_monitor_ok"] is False
    assert alerts.count("MONITOR_PERSISTENCE_STALE") == 1
    record = ops.read(tmp_path / "maintenance/operational-guards/last.json", {})
    assert record["monitor_incident_since"] == observed.isoformat()

    # An explicitly supplied time remains authoritative for offline callers.
    finished = start + timedelta(seconds=1)
    result = ops.inspect_operations(state=tmp_path, now=start, alert=alert)
    assert result["scheduled_monitor_status"] == "UNREADABLE"
