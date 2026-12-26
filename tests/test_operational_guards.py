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
    ops.cold.atomic_json(heartbeat, {"status": "MONITOR_OK", "timestamp": now.isoformat(),
                                     "positions_failed": 0, "event_count": 0})
    record_attempt(tmp_path / "health", "monitor", "SUCCEEDED", started_at=now.isoformat(), now=now)
    assert ops.inspect_operations(state=tmp_path, now=now, alert=alert)["scheduled_monitor_ok"] is True
    assert events.count("MONITOR_PERSISTENCE_STALE") == events.count("MONITOR_PERSISTENCE_RECOVERED") == 1
