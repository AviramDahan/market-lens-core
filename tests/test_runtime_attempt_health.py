import copy
import json
import sys
from datetime import datetime, timedelta, timezone

import pytest

from app.runtime_health import (merge_runtime_health, record_attempt, monitor_heartbeat_fingerprint,
                                monitor_runtime_status)
from deploy.hetzner import run_runtime

NOW = datetime(2026, 10, 22, 13, 1, tzinfo=timezone.utc)


@pytest.fixture
def health_root(tmp_path, monkeypatch):
    monkeypatch.setenv("MARKET_LENS_HOST_MONITOR_ENABLED", "true")
    monkeypatch.setenv("MARKET_LENS_HOST_STATUS_DIR", str(tmp_path))
    return tmp_path


def dashboard(stamp=None):
    return {"latest_run": {"run_status": "COMPLETE", "run_id": "old-scan"},
            "system_health": {"status": "ok", "notes": [],
                              "latest_scan_at": stamp or (NOW - timedelta(days=1)).isoformat()},
            "open_positions": [], "summary": {"cash": 100532.90}}


def test_failed_attempt_overrides_false_ok_even_without_positions(health_root):
    record_attempt(health_root, "scanner", "FAILED", started_at=NOW.isoformat(),
                   failure_code="CHECKPOINT_HEADROOM_INSUFFICIENT", now=NOW)
    data = dashboard(NOW.isoformat())
    before = copy.deepcopy(data)
    merge_runtime_health(data, now=NOW)
    assert data["system_health"]["status"] == "attention"
    assert data["system_health"]["runtime_components"]["scanner"]["status"] == "FAILED"
    assert "CHECKPOINT_HEADROOM" in data["system_health"]["notes"][0]
    for key in ("latest_run", "summary", "open_positions"):
        assert data[key] == before[key]


def test_missing_scheduled_scan_is_detected_before_36_hours(health_root):
    data = dashboard()
    merge_runtime_health(data, now=NOW)
    assert data["system_health"]["runtime_components"]["scanner"]["status"] == "MISSED_SCHEDULE"


def test_fresh_success_has_no_warning(health_root):
    record_attempt(health_root, "scanner", "SUCCEEDED", started_at=NOW.isoformat(), now=NOW)
    data = dashboard(NOW.isoformat())
    merge_runtime_health(data, now=NOW)
    assert data["system_health"]["status"] == "ok"
    assert data["system_health"]["notes"] == []


def test_running_attempt_has_bounded_grace(health_root):
    record_attempt(health_root, "scanner", "RUNNING", started_at=NOW.isoformat(), now=NOW)
    data = dashboard()
    merge_runtime_health(data, now=NOW + timedelta(minutes=49))
    assert data["system_health"]["runtime_components"]["scanner"]["status"] == "RUNNING"
    merge_runtime_health(data, now=NOW + timedelta(minutes=51))
    assert data["system_health"]["runtime_components"]["scanner"]["status"] == "STALE_RUNNING"


@pytest.mark.parametrize("contents", ['secret-token-invalid-json', '[1,2]', '{"status":"BAD"}'])
def test_corrupt_status_is_visible_without_exposing_contents(health_root, contents):
    (health_root / "scanner.json").write_text(contents)
    data = dashboard()
    merge_runtime_health(data, now=NOW)
    assert data["system_health"]["runtime_components"]["scanner"]["status"] == "UNREADABLE"
    assert "secret-token" not in json.dumps(data)


def test_status_updates_do_not_rewrite_old_snapshots_or_portfolio(health_root):
    record_attempt(health_root, "scanner", "FAILED", started_at=NOW.isoformat(), now=NOW)
    data = dashboard()
    merge_runtime_health(data, now=NOW)
    record_attempt(health_root, "scanner", "SUCCEEDED", started_at=NOW.isoformat(), now=NOW)
    data["system_health"]["latest_scan_at"] = NOW.isoformat()
    merge_runtime_health(data, now=NOW)
    assert data["system_health"]["notes"] == []
    assert data["latest_run"]["run_id"] == "old-scan"
    assert not list(health_root.glob('*.tmp'))


@pytest.mark.parametrize("failure", [None, RuntimeError("Insufficient checkpoint headroom; no success recorded"),
                                    ValueError("secret-value-should-never-be-persisted")])
def test_runtime_cli_writes_real_outcome_with_safe_diagnostics(tmp_path, monkeypatch, failure):
    monkeypatch.setattr(run_runtime, "STATE", tmp_path)
    monkeypatch.setattr(sys, "argv", ["run_runtime.py", "scanner"])
    monkeypatch.setattr(run_runtime, "report_runtime_alert", lambda *_: None)
    def execute():
        current = json.loads((tmp_path / 'health/scanner.json').read_text())
        assert current["status"] == "RUNNING"
        if failure:
            raise failure
    monkeypatch.setattr(run_runtime, "main", execute)
    assert run_runtime.cli() == (1 if failure else 0)
    text = (tmp_path / 'health/scanner.json').read_text()
    assert json.loads(text)["status"] == ("FAILED" if failure else "SUCCEEDED")
    assert 'secret-value' not in text


def test_non_host_deployments_are_unchanged(monkeypatch):
    monkeypatch.delenv("MARKET_LENS_HOST_MONITOR_ENABLED", raising=False)
    data = dashboard()
    original = copy.deepcopy(data)
    merge_runtime_health(data, now=NOW)
    assert data == original


def monitor_heartbeat(at, *, status="MONITOR_OK", run="monitor_fixture"):
    return {"run_id": run, "timestamp": at.isoformat(), "status": status,
            "positions_failed": 0, "event_count": 0}


def bound(at, heartbeat, *, started=None, completed=None):
    return {"status": "SUCCEEDED", "started_at": (started or at).isoformat(),
            "updated_at": (completed or at).isoformat(),
            "monitor_heartbeat_sha256": monitor_heartbeat_fingerprint(heartbeat)}


def test_monitor_stale_success_raises_attention_and_no_event_recovers(health_root, monkeypatch):
    now = NOW + timedelta(hours=3)
    beat = health_root / "latest_status.json"
    monkeypatch.setenv("MARKET_LENS_MONITOR_HEARTBEAT_PATH", str(beat))
    old = now - timedelta(days=2)
    record_attempt(health_root, "scanner", "SUCCEEDED", started_at=now.isoformat(), now=now)
    record_attempt(health_root, "monitor", "SUCCEEDED", started_at=old.isoformat(), now=old,
                   monitor_heartbeat=monitor_heartbeat(old))
    beat.write_text(json.dumps(monitor_heartbeat(old)))
    data = dashboard(now.isoformat())
    merge_runtime_health(data, now=now)
    assert data["system_health"]["runtime_components"]["monitor"]["status"] == "MISSED_SCHEDULE"
    assert data["system_health"]["status"] == "attention"
    record_attempt(health_root, "monitor", "RUNNING", started_at=now.isoformat(), now=now)
    merge_runtime_health(data, now=now + timedelta(minutes=6))
    assert data["system_health"]["runtime_components"]["monitor"]["status"] == "RUNNING"
    assert data["system_health"]["runtime_components"]["monitor"]["recovery_pending"] is True
    assert data["system_health"]["status"] == "attention"
    current_heartbeat = monitor_heartbeat(now)
    record_attempt(health_root, "monitor", "SUCCEEDED", started_at=now.isoformat(),
                   now=now+timedelta(minutes=7), monitor_heartbeat=current_heartbeat)
    beat.write_text(json.dumps(current_heartbeat))
    merge_runtime_health(data, now=now + timedelta(minutes=7))
    assert data["system_health"]["runtime_components"]["monitor"]["status"] == "SUCCEEDED"
    assert data["system_health"]["status"] == "ok"


def test_monitor_grace_and_invalid_degraded_running_evidence():
    from app.runtime_health import monitor_runtime_status
    now = datetime(2026, 12, 24, 14, 40, tzinfo=timezone.utc)
    heartbeat = monitor_heartbeat(now)
    attempt = bound(now, heartbeat)
    assert monitor_runtime_status({}, {}, now) == "GRACE"
    assert monitor_runtime_status({}, {}, now+timedelta(minutes=10)) == "MISSED_SCHEDULE"
    assert monitor_runtime_status(attempt, heartbeat, now) == "SUCCEEDED"
    degraded = heartbeat | {"status": "MONITOR_DEGRADED"}
    assert monitor_runtime_status(bound(now, degraded), degraded, now) == "DEGRADED"
    assert monitor_runtime_status(attempt, degraded, now) == "UNREADABLE"
    assert monitor_runtime_status(attempt, heartbeat | {"timestamp": "bad"}, now) == "UNREADABLE"
    assert monitor_runtime_status(attempt | {"updated_at": (now+timedelta(minutes=1)).isoformat()}, heartbeat, now) == "UNREADABLE"
    assert monitor_runtime_status(attempt, heartbeat, now+timedelta(hours=8)) == "NOT_DUE"
    assert monitor_runtime_status(attempt, heartbeat, now+timedelta(days=2)) == "NOT_DUE"
    assert monitor_runtime_status(attempt | {"status":"RUNNING"}, {}, now+timedelta(minutes=51)) == "STALE_RUNNING"
    # Existing job runs outside early-close and on weekday holidays; no entry-calendar change.
    assert monitor_runtime_status({}, {}, now+timedelta(hours=5)) == "MISSED_SCHEDULE"
    assert monitor_runtime_status({}, {}, now+timedelta(days=1,hours=1)) == "MISSED_SCHEDULE"


def test_future_scanner_success_is_not_fresh_evidence(health_root):
    data = dashboard((NOW + timedelta(hours=1)).isoformat())
    record_attempt(health_root, "scanner", "SUCCEEDED", started_at=NOW.isoformat(), now=NOW)
    merge_runtime_health(data, now=NOW)
    assert data["system_health"]["runtime_components"]["scanner"]["status"] == "UNREADABLE"


def test_recent_wrapper_cannot_rejuvenate_40_minute_old_monitor_heartbeat():
    now = datetime(2026, 12, 7, 17, tzinfo=timezone.utc)
    heartbeat = monitor_heartbeat(now-timedelta(minutes=40))
    attempt = bound(now, heartbeat, started=now-timedelta(minutes=45))
    assert monitor_runtime_status(attempt, heartbeat, now) == "MISSED_SCHEDULE"
    # Fresh at wrapper completion but expired by the current observation.
    heartbeat = monitor_heartbeat(now-timedelta(minutes=11))
    attempt = bound(now, heartbeat, started=now-timedelta(minutes=12), completed=now-timedelta(minutes=5))
    assert monitor_runtime_status(attempt, heartbeat, now) == "MISSED_SCHEDULE"
    recent = monitor_heartbeat(now-timedelta(minutes=3))
    assert monitor_runtime_status(bound(now-timedelta(minutes=3), recent, completed=now), recent, now) == "SUCCEEDED"
    assert monitor_runtime_status(bound(now-timedelta(minutes=3), recent, completed=now), recent, now,
                                  recovery_after=(now-timedelta(minutes=1)).isoformat()) == "RECOVERY_PENDING"
    assert monitor_runtime_status(bound(now-timedelta(minutes=3), recent, completed=now),
                                  recent | {"run_id": "different_monitor_run"}, now) == "UNREADABLE"
    assert monitor_runtime_status({"status": "SUCCEEDED", "started_at": now.isoformat(),
                                   "updated_at": now.isoformat()}, monitor_heartbeat(now), now) == "UNREADABLE"


def test_failure_at_last_scheduled_minute_survives_window_and_only_bound_success_recovers(health_root, monkeypatch):
    last_slot = datetime(2026, 12, 7, 21, 5, tzinfo=timezone.utc)  # 16:05 ET
    beat_path = health_root / "latest_status.json"
    monkeypatch.setenv("MARKET_LENS_MONITOR_HEARTBEAT_PATH", str(beat_path))
    record_attempt(health_root, "monitor", "FAILED", started_at=last_slot.isoformat(), now=last_slot)
    failure = json.loads((health_root / "monitor.json").read_text())
    assert monitor_runtime_status(failure, {}, last_slot+timedelta(minutes=1)) == "FAILED"
    data = dashboard(last_slot.isoformat())
    merge_runtime_health(data, now=last_slot+timedelta(minutes=1))
    assert data["system_health"]["runtime_components"]["monitor"]["status"] == "FAILED"
    retry = last_slot+timedelta(minutes=2)
    record_attempt(health_root, "monitor", "RUNNING", started_at=retry.isoformat(), now=retry)
    running = json.loads((health_root / "monitor.json").read_text())
    assert monitor_runtime_status(running, {}, retry) == "RECOVERY_PENDING"
    # A changed wrapper alone, or mismatching file, cannot clear failure.
    record_attempt(health_root, "monitor", "SUCCEEDED", started_at=retry.isoformat(),
                   now=retry, monitor_heartbeat=monitor_heartbeat(last_slot-timedelta(minutes=1)))
    invalid = json.loads((health_root / "monitor.json").read_text())
    assert invalid["monitor_failure_at"] == failure["monitor_failure_at"]
    assert monitor_runtime_status(invalid, monitor_heartbeat(retry), retry) == "UNREADABLE"
    record_attempt(health_root, "monitor", "RUNNING", started_at=retry.isoformat(), now=retry)
    heartbeat = monitor_heartbeat(retry)
    record_attempt(health_root, "monitor", "SUCCEEDED", started_at=retry.isoformat(),
                   now=retry+timedelta(minutes=1), monitor_heartbeat=heartbeat)
    completed = json.loads((health_root / "monitor.json").read_text())
    assert "monitor_failure_at" not in completed
    beat_path.write_text(json.dumps(heartbeat))
    late = last_slot+timedelta(minutes=25)
    assert monitor_runtime_status(completed, heartbeat, late) == "NOT_DUE"
    assert monitor_runtime_status(completed, heartbeat, late, recovery_after=last_slot.isoformat()) == "SUCCEEDED"
    # Delayed observation of an older completion cannot authenticate recovery.
    assert monitor_runtime_status(completed, heartbeat, late,
                                  recovery_after=(retry+timedelta(minutes=2)).isoformat()) == "RECOVERY_PENDING"


@pytest.mark.parametrize("raw", [[], {}, True, 123, None])
def test_malformed_status_fails_closed_on_both_components(health_root, raw):
    now = datetime(2026, 12, 7, 17, tzinfo=timezone.utc)
    for component in ("scanner", "monitor"):
        (health_root / f"{component}.json").write_text(json.dumps({"status": raw}))
    data = dashboard(now.isoformat())
    merge_runtime_health(data, now=now)
    assert data["system_health"]["status"] == "attention"
    for component in ("scanner", "monitor"):
        state = data["system_health"]["runtime_components"][component]
        assert state["status"] == state["last_attempt_status"] == "UNREADABLE"
    assert monitor_runtime_status({"status":raw}, {}, now+timedelta(hours=8)) == "UNREADABLE"


def test_cli_binds_returned_worker_heartbeat_to_completed_monitor_attempt(tmp_path, monkeypatch):
    monkeypatch.setattr(run_runtime, "STATE", tmp_path)
    monkeypatch.setattr(sys, "argv", ["run_runtime.py", "monitor"])
    monkeypatch.setattr(run_runtime, "report_runtime_alert", lambda *_: pytest.fail("unexpected alert"))
    evidence = {}
    def execute():
        evidence.update(monitor_heartbeat(datetime.now(timezone.utc)))
        return evidence
    monkeypatch.setattr(run_runtime, "main", execute)
    assert run_runtime.cli() == 0
    attempt = json.loads((tmp_path/"health/monitor.json").read_text())
    assert attempt["monitor_heartbeat_sha256"] == monitor_heartbeat_fingerprint(evidence)
    assert monitor_runtime_status(attempt, evidence, datetime.now(timezone.utc)) == "SUCCEEDED"


def test_monitor_read_retries_once_if_a_new_attempt_starts_between_files(monkeypatch, tmp_path):
    from app import runtime_health as runtime
    at = datetime(2026, 12, 7, 17, tzinfo=timezone.utc)
    completed = bound(at, monitor_heartbeat(at))
    running = {"status": "RUNNING", "started_at": at.isoformat(), "updated_at": at.isoformat()}
    next_heartbeat = monitor_heartbeat(at, run="monitor_new")
    attempts = iter([completed, running, running, running])
    attempt_path, heartbeat_path = tmp_path/"attempt", tmp_path/"heartbeat"
    monkeypatch.setattr(runtime, "read_status",
                        lambda p: next(attempts) if p == attempt_path else next_heartbeat)
    source, heartbeat = runtime.read_monitor_inputs(attempt_path, heartbeat_path)
    assert source == running and heartbeat == next_heartbeat
    assert runtime.monitor_runtime_status(source, heartbeat, at) == "RUNNING"
    attempts = iter([completed, running, running, completed])
    assert runtime.read_monitor_inputs(attempt_path, heartbeat_path) == ({"status":"UNREADABLE"}, {})
