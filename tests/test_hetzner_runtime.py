import json
import os
import subprocess
from collections import namedtuple

import pytest

from deploy.hetzner import run_runtime as runtime


def test_archive_persistence_never_adds_or_pushes_generated_git_data(tmp_path, monkeypatch):
    calls = []
    class Backend:
        def __init__(self, *_args):
            self.root = tmp_path / "checkpoints"
        def save(self, revision):
            calls.append(revision)
            return {"manifest": {"generation": "verified-generation"}}
    monkeypatch.setattr(runtime, "archive_enabled", lambda: True)
    monkeypatch.setattr(runtime, "Checkpoints", Backend)
    monkeypatch.setattr(runtime, "output", lambda *_args: "source-revision")
    monkeypatch.setattr(runtime, "run", lambda *_args, **_kwargs: pytest.fail("Archive backend used git mutation"))
    assert runtime.persist("scanner") is True
    runtime.persist_notification_receipts()
    assert calls == ["source-revision", "source-revision"]


def test_archive_preflight_refuses_remote_generated_data_commits(tmp_path, monkeypatch):
    monkeypatch.setenv("MARKET_LENS_HETZNER_WRITER_ENABLED", "true")
    monkeypatch.setenv("MARKET_LENS_OLD_WRITERS_DISABLED", "true")
    tracker = tmp_path / "tracker.xlsx"
    tracker.touch()
    monkeypatch.setattr(runtime, "TRACKER", tracker)
    monkeypatch.setattr(runtime, "archive_enabled", lambda: True)
    calls = []
    def fake_output(*args):
        if args[1] == "status":
            assert ":(exclude)agent_tracker" in args
            return ""
        if args[1] == "rev-parse":
            return "local" if args[2] == "HEAD" else "exact-remote"
        if args[1] == "merge-base":
            return "local"
        if args[1] == "log":
            assert "HEAD..exact-remote" in args
            return "incoming-generated-commit"
        raise AssertionError(args)
    monkeypatch.setattr(runtime, "output", fake_output)
    monkeypatch.setattr(runtime, "run", lambda *args, **_kwargs: calls.append(args))
    with pytest.raises(RuntimeError, match="refusing to overwrite"):
        runtime.require_live_preflight()
    assert not any("merge" in args for args in calls)


def test_archive_preflight_is_offline_when_source_pin_is_unchanged(tmp_path, monkeypatch):
    monkeypatch.setenv("MARKET_LENS_HETZNER_WRITER_ENABLED", "true")
    monkeypatch.setenv("MARKET_LENS_OLD_WRITERS_DISABLED", "true")
    monkeypatch.setattr(runtime, "STATE", tmp_path)
    tracker = tmp_path / "tracker.xlsx"
    tracker.touch()
    monkeypatch.setattr(runtime, "TRACKER", tracker)
    (tmp_path / "deployed_revision").write_text("deployed")
    monkeypatch.setattr(runtime, "archive_enabled", lambda: True)
    monkeypatch.setattr(runtime, "output", lambda *args: "same" if args[1] == "rev-parse" else "")
    monkeypatch.setattr(runtime, "run", lambda *_args, **_kwargs: pytest.fail("Pinned preflight accessed Git network"))
    monkeypatch.setattr(runtime, "check_disk_capacity", lambda: None)

    class Backend:
        def __init__(self, *_args):
            self.root = tmp_path / "checkpoints"

        def recover(self):
            return {"verified": True}

        def receipts_changed(self, receipt):
            assert receipt == {"verified": True}
            return False

    monkeypatch.setattr(runtime, "Checkpoints", Backend)
    runtime.require_live_preflight()


def test_archive_preflight_requires_deployment_instead_of_auto_merging_source(tmp_path, monkeypatch):
    monkeypatch.setenv("MARKET_LENS_HETZNER_WRITER_ENABLED", "true")
    monkeypatch.setenv("MARKET_LENS_OLD_WRITERS_DISABLED", "true")
    tracker = tmp_path / "tracker.xlsx"
    tracker.touch()
    monkeypatch.setattr(runtime, "TRACKER", tracker)
    monkeypatch.setattr(runtime, "archive_enabled", lambda: True)

    def output(*args):
        return {"status": "", "rev-parse": "local" if args[2] == "HEAD" else "remote",
                "merge-base": "local", "log": ""}[args[1]]

    monkeypatch.setattr(runtime, "output", output)
    monkeypatch.setattr(runtime, "run", lambda *_args, **_kwargs: pytest.fail("Source changed without deployment"))
    with pytest.raises(RuntimeError, match="deploy the pinned revision"):
        runtime.require_live_preflight()


def test_preflight_preserves_actual_porcelain_columns_for_receipt_recovery(tmp_path, monkeypatch):
    monkeypatch.setenv("MARKET_LENS_HETZNER_WRITER_ENABLED", "true")
    monkeypatch.setenv("MARKET_LENS_OLD_WRITERS_DISABLED", "true")
    monkeypatch.setattr(runtime, "STATE", tmp_path)
    tracker = tmp_path / "tracker.xlsx"
    tracker.touch()
    monkeypatch.setattr(runtime, "TRACKER", tracker)
    (tmp_path / "deployed_revision").write_text("release")
    calls = []
    recovered = False

    def fake_output(args, **kwargs):
        if args[:3] == ("git", "status", "--porcelain"):
            return "" if recovered else " M agent_results/telegram_notifications.jsonl\n"
        if args[:2] == ("git", "rev-parse"):
            return "head\n"
        return ""

    def persist():
        nonlocal recovered
        recovered = True
        calls.append("persist_receipts")

    monkeypatch.setattr(runtime.subprocess, "check_output", fake_output)
    monkeypatch.setattr(runtime, "run", lambda *_a, **_k: None)
    monkeypatch.setattr(runtime, "persist_notification_receipts", persist)
    monkeypatch.setattr(runtime, "check_disk_capacity", lambda: None)
    monkeypatch.setattr(runtime, "deliver", lambda *_a: pytest.fail("No pending outbox; do not resend"))
    runtime.require_live_preflight()
    assert calls == ["persist_receipts"]


def test_push_backup_retries_transient_rejection(monkeypatch):
    attempts = []
    delays = []

    def fake_run(*args, **kwargs):
        attempts.append((args, kwargs))
        if len(attempts) == 1:
            raise subprocess.CalledProcessError(1, args)

    monkeypatch.setattr(runtime, "run", fake_run)
    monkeypatch.setattr(runtime.time, "sleep", delays.append)

    runtime.push_backup()

    assert len(attempts) == 2
    assert all(args == ("git", "push", "origin", "HEAD:main") for args, _ in attempts)
    assert all(kwargs["timeout"] == 90 for _, kwargs in attempts)
    assert delays == [2]


def test_push_backup_fails_closed_after_bounded_retries(monkeypatch):
    attempts = []
    delays = []

    def reject(*args, **_kwargs):
        attempts.append(args)
        raise subprocess.CalledProcessError(1, args)

    monkeypatch.setattr(runtime, "run", reject)
    monkeypatch.setattr(runtime.time, "sleep", delays.append)

    with pytest.raises(subprocess.CalledProcessError):
        runtime.push_backup()

    assert len(attempts) == 3
    assert delays == [2, 5]


def test_writer_is_disabled_by_default(monkeypatch):
    monkeypatch.delenv("MARKET_LENS_HETZNER_WRITER_ENABLED", raising=False)
    with pytest.raises(RuntimeError, match="disabled"):
        runtime.require_live_preflight()


def test_legacy_writer_must_be_disabled(monkeypatch):
    monkeypatch.setenv("MARKET_LENS_HETZNER_WRITER_ENABLED", "true")
    monkeypatch.delenv("MARKET_LENS_OLD_WRITERS_DISABLED", raising=False)
    with pytest.raises(RuntimeError, match="Legacy"):
        runtime.require_live_preflight()


def test_worker_uses_service_docker_group_without_sudo(monkeypatch):
    commands = []
    monkeypatch.setattr(runtime, "run", lambda *args, **kwargs: commands.append((args, kwargs)))

    runtime.worker(["python", "-c", "pass"], timeout=30)

    args, kwargs = commands[0]
    assert args[0:4] == ("docker", "compose", "-f", str(runtime.COMPOSE))
    assert args[-4:] == ("worker", "python", "-c", "pass")
    assert kwargs["timeout"] == 30


@pytest.mark.parametrize("changed,blocked", [
    ("agent/ops_health_check.py", False),
    ("agent/production_smoke.py", False),
    ("agent/ops_health_check.py\nagent/position_monitor.py", True),
    ("agent/production_smoke.py\nagent/position_monitor.py", True),
])
def test_host_only_checker_does_not_require_worker_rebuild(tmp_path, monkeypatch, changed, blocked):
    monkeypatch.setenv("MARKET_LENS_HETZNER_WRITER_ENABLED", "true")
    monkeypatch.setenv("MARKET_LENS_OLD_WRITERS_DISABLED", "true")
    monkeypatch.setattr(runtime, "STATE", tmp_path)
    (tmp_path / "deployed_revision").write_text("old-revision")
    tracker = tmp_path / "tracker.xlsx"
    tracker.write_bytes(b"fixture")
    monkeypatch.setattr(runtime, "TRACKER", tracker)
    monkeypatch.setattr(runtime, "run", lambda *_args, **_kwargs: None)

    def git_output(*args, **_kwargs):
        if args[1] == "status":
            return ""
        if args[1] == "rev-parse":
            return "same-revision"
        if args[1] == "diff":
            return changed
        raise AssertionError(args)

    monkeypatch.setattr(runtime, "output", git_output)
    if blocked:
        with pytest.raises(RuntimeError, match="agent/position_monitor.py"):
            runtime.require_live_preflight()
    else:
        runtime.require_live_preflight()


def test_unpersisted_notification_blocks_next_trade_run(tmp_path, monkeypatch):
    monkeypatch.setenv("MARKET_LENS_HETZNER_WRITER_ENABLED", "true")
    monkeypatch.setenv("MARKET_LENS_OLD_WRITERS_DISABLED", "true")
    monkeypatch.setattr(runtime, "STATE", tmp_path)
    tracker = tmp_path / "tracker.xlsx"
    tracker.write_bytes(b"fixture")
    monkeypatch.setattr(runtime, "TRACKER", tracker)
    (tmp_path / "outbox").mkdir()
    (tmp_path / "outbox/scanner.json").write_text("{}")
    monkeypatch.setattr(runtime, "output", lambda *_args: " M agent_tracker/tracker.xlsx")
    with pytest.raises(RuntimeError, match="unpersisted"):
        runtime.require_live_preflight()


def test_preflight_retries_local_backup_then_delivers_pending_alert(tmp_path, monkeypatch):
    monkeypatch.setenv("MARKET_LENS_HETZNER_WRITER_ENABLED", "true")
    monkeypatch.setenv("MARKET_LENS_OLD_WRITERS_DISABLED", "true")
    monkeypatch.setattr(runtime, "STATE", tmp_path)
    tracker = tmp_path / "tracker.xlsx"
    tracker.write_bytes(b"fixture")
    monkeypatch.setattr(runtime, "TRACKER", tracker)
    (tmp_path / "deployed_revision").write_text("deployed")
    (tmp_path / "outbox").mkdir()
    (tmp_path / "outbox/scanner.json").write_text("{}")
    calls = []
    backed_up = False

    def fake_output(*args):
        if args[1] == "status":
            return ""
        if args[1] == "rev-parse":
            return "local" if args[2] == "HEAD" else ("local" if backed_up else "remote")
        if args[1] == "merge-base":
            return "remote"
        if args[1] == "diff":
            return ""
        raise AssertionError(args)

    def fake_push():
        nonlocal backed_up
        calls.append("push")
        backed_up = True

    monkeypatch.setattr(runtime, "output", fake_output)
    monkeypatch.setattr(runtime, "run", lambda *args, **_kwargs: calls.append(args))
    monkeypatch.setattr(runtime, "push_backup", fake_push)
    monkeypatch.setattr(runtime, "deliver", lambda kind: calls.append(f"deliver:{kind}"))

    runtime.require_live_preflight()
    assert calls.index("push") < calls.index("deliver:scanner")


def test_preflight_retries_receipt_only_state_without_resending(tmp_path, monkeypatch):
    monkeypatch.setenv("MARKET_LENS_HETZNER_WRITER_ENABLED", "true")
    monkeypatch.setenv("MARKET_LENS_OLD_WRITERS_DISABLED", "true")
    monkeypatch.setattr(runtime, "STATE", tmp_path)
    tracker = tmp_path / "tracker.xlsx"
    tracker.write_bytes(b"fixture")
    monkeypatch.setattr(runtime, "TRACKER", tracker)
    (tmp_path / "deployed_revision").write_text("deployed")
    calls = []

    def fake_output(*args):
        if args[1] == "status":
            return " M agent_results/telegram_notifications.jsonl" if "receipts" not in calls else ""
        if args[1] == "rev-parse":
            return "same"
        if args[1] == "diff":
            return ""
        raise AssertionError(args)

    monkeypatch.setattr(runtime, "output", fake_output)
    monkeypatch.setattr(runtime, "run", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(runtime, "persist_notification_receipts", lambda: calls.append("receipts"))
    monkeypatch.setattr(runtime, "deliver", lambda *_args: pytest.fail("No pending outbox"))

    runtime.require_live_preflight()
    assert calls == ["receipts"]


def test_diverged_backup_never_dispatches_pending_alert(tmp_path, monkeypatch):
    monkeypatch.setenv("MARKET_LENS_HETZNER_WRITER_ENABLED", "true")
    monkeypatch.setenv("MARKET_LENS_OLD_WRITERS_DISABLED", "true")
    monkeypatch.setattr(runtime, "STATE", tmp_path)
    tracker = tmp_path / "tracker.xlsx"
    tracker.write_bytes(b"fixture")
    monkeypatch.setattr(runtime, "TRACKER", tracker)
    (tmp_path / "outbox").mkdir()
    (tmp_path / "outbox/monitor.json").write_text("{}")

    def fake_output(*args):
        return {"status": "", "rev-parse": "local" if args[2] == "HEAD" else "remote",
                "merge-base": "older"}[args[1]]

    monkeypatch.setattr(runtime, "output", fake_output)
    monkeypatch.setattr(runtime, "run", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(runtime, "deliver", lambda *_args: pytest.fail("Diverged history delivered alert"))
    with pytest.raises(RuntimeError, match="diverged"):
        runtime.require_live_preflight()


def test_low_disk_warns_without_deleting_or_blocking(monkeypatch):
    Usage = namedtuple("Usage", "total used free")
    monkeypatch.setattr(runtime.shutil, "disk_usage", lambda *_args: Usage(75, 65, 10 * 1024 ** 3))
    alerts = []
    monkeypatch.setattr(runtime, "report_runtime_alert", lambda *args: alerts.append(args))
    runtime.check_disk_capacity()
    assert alerts == [("scanner", "DISK_LOW")]


def test_monitor_noop_stays_local(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime, "REPO", tmp_path)
    monkeypatch.setattr(runtime, "STATE", tmp_path / "state")
    tracker = tmp_path / "tracker.xlsx"
    tracker.write_bytes(b"unchanged")
    monkeypatch.setattr(runtime, "TRACKER", tracker)
    heartbeat = runtime.STATE / "monitor/latest_status.json"
    heartbeat.parent.mkdir(parents=True)
    heartbeat.write_text(json.dumps({"status": "MONITOR_OK", "event_count": 0}))
    calls = []
    monkeypatch.setattr(runtime, "require_live_preflight", lambda: None)
    def fake_worker(*args, **_kwargs):
        calls.append(args)
        os.utime(heartbeat, ns=(heartbeat.stat().st_atime_ns, heartbeat.stat().st_mtime_ns + 1_000_000_000))

    monkeypatch.setattr(runtime, "worker", fake_worker)
    monkeypatch.setattr(runtime, "persist", lambda *_: pytest.fail("No-op monitor persisted"))
    monkeypatch.setattr(runtime, "deliver", lambda *_: pytest.fail("No-op monitor notified"))

    runtime.execute("monitor")

    assert len(calls) == 1
    assert calls[0][0] == ["python", "agent/position_monitor.py"]


@pytest.mark.parametrize('changed', [False, True])
def test_monitor_heartbeat_content_disambiguates_coalesced_mtime(tmp_path, monkeypatch, changed):
    monkeypatch.setattr(runtime, 'REPO', tmp_path)
    monkeypatch.setattr(runtime, 'STATE', tmp_path / 'state')
    tracker=tmp_path/'tracker.xlsx'
    tracker.write_bytes(b'unchanged portfolio')
    monkeypatch.setattr(runtime,'TRACKER',tracker)
    heartbeat=runtime.STATE/'monitor/latest_status.json'
    heartbeat.parent.mkdir(parents=True)
    heartbeat.write_text(json.dumps(dict(status='MONITOR_OK',event_count=0,run_id='previous')))
    stamp=heartbeat.stat()
    monkeypatch.setattr(runtime,'require_live_preflight',lambda:None)
    def worker(*args,**kwargs):
        if changed:
            heartbeat.write_text(json.dumps(dict(status='MONITOR_OK',event_count=0,run_id='current')))
            os.utime(heartbeat,ns=(stamp.st_atime_ns,stamp.st_mtime_ns))
    monkeypatch.setattr(runtime,'worker',worker)
    monkeypatch.setattr(runtime,'persist',lambda *_:pytest.fail('No-op should not persist'))
    if changed:
        runtime.execute('monitor')
    else:
        with pytest.raises(RuntimeError,match='fresh heartbeat'):
            runtime.execute('monitor')
    assert tracker.read_bytes()==b'unchanged portfolio'


def test_scanner_cannot_notify_if_persistence_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime, "REPO", tmp_path)
    monkeypatch.setattr(runtime, "STATE", tmp_path / "state")
    tracker = tmp_path / "tracker.xlsx"
    tracker.write_bytes(b"fixture")
    monkeypatch.setattr(runtime, "TRACKER", tracker)
    results = tmp_path / "agent_results/runtime"
    results.mkdir(parents=True)
    monkeypatch.setattr(runtime, "require_live_preflight", lambda: None)

    def fake_worker(command, **_kwargs):
        if command == ["python", "agent/market_lens_ui_agent.py"]:
            (results / "market_lens_agent_20261003_120000.json").write_text(
                json.dumps({"run_status": "COMPLETE", "result_cards_read": 3})
            )

    monkeypatch.setattr(runtime, "worker", fake_worker)
    monkeypatch.setattr(runtime, "persist", lambda *_: (_ for _ in ()).throw(RuntimeError("push failed")))
    monkeypatch.setattr(runtime, "deliver", lambda *_: pytest.fail("Notification before persistence"))

    with pytest.raises(RuntimeError, match="push failed"):
        runtime.execute("scanner")


def test_scanner_rejects_missing_or_failed_scan_record(tmp_path, monkeypatch):
    runtime_dir = tmp_path / "runtime"
    runtime_dir.mkdir()
    monkeypatch.setattr(runtime, "REPO", tmp_path)

    with pytest.raises(RuntimeError, match="Expected one new scanner record"):
        runtime.latest_scan_record(set())

    (runtime_dir / "market_lens_agent_20261003_120000.json").write_text(
        json.dumps({"run_status": "AUTH_FAILED", "result_cards_read": 0})
    )
    (tmp_path / "agent_results").mkdir()
    runtime_dir.rename(tmp_path / "agent_results/runtime")
    with pytest.raises(RuntimeError, match="successful, nonempty scan"):
        runtime.latest_scan_record(set())


def test_monitor_event_without_tracker_change_is_not_persisted(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime, "REPO", tmp_path)
    monkeypatch.setattr(runtime, "STATE", tmp_path / "state")
    tracker = tmp_path / "tracker.xlsx"
    tracker.write_bytes(b"unchanged")
    monkeypatch.setattr(runtime, "TRACKER", tracker)
    heartbeat = runtime.STATE / "monitor/latest_status.json"
    heartbeat.parent.mkdir(parents=True)
    heartbeat.write_text(json.dumps({"status": "MONITOR_OK", "event_count": 1}))
    monkeypatch.setattr(runtime, "require_live_preflight", lambda: None)
    def fake_worker(*_args, **_kwargs):
        os.utime(heartbeat, ns=(heartbeat.stat().st_atime_ns, heartbeat.stat().st_mtime_ns + 1_000_000_000))

    monkeypatch.setattr(runtime, "worker", fake_worker)
    monkeypatch.setattr(runtime, "persist", lambda *_: pytest.fail("Unsaved event persisted"))

    with pytest.raises(RuntimeError, match="without a saved portfolio change"):
        runtime.execute("monitor")


@pytest.mark.parametrize("delivery_fails", [False, True])
def test_monitor_receipt_requires_persistence_and_delivery(tmp_path, monkeypatch, delivery_fails):
    monkeypatch.setattr(runtime, "REPO", tmp_path)
    monkeypatch.setattr(runtime, "STATE", tmp_path / "state")
    tracker = tmp_path / "tracker.xlsx"
    tracker.write_bytes(b"before")
    monkeypatch.setattr(runtime, "TRACKER", tracker)
    heartbeat = runtime.STATE / "monitor/latest_status.json"
    heartbeat.parent.mkdir(parents=True)
    heartbeat.write_text(json.dumps({"status": "MONITOR_OK", "event_count": 0}))
    outbox = runtime.STATE / "outbox/monitor.json"
    outbox.parent.mkdir()
    monkeypatch.setattr(runtime, "require_live_preflight", lambda: None)

    def fake_worker(command, **_kwargs):
        if command == ["python", "agent/position_monitor.py"]:
            heartbeat.write_text(json.dumps({
                "run_id": "monitor-test", "status": "MONITOR_OK", "event_count": 1,
            }))
            tracker.write_bytes(b"tp1-saved")
            outbox.write_text("{}")

    def fake_deliver(_kind):
        assert not (runtime.STATE / "monitor/latest_persisted.json").exists()
        if delivery_fails:
            raise runtime.RuntimeDeliveryFailure("delivery failed")

    monkeypatch.setattr(runtime, "worker", fake_worker)
    monkeypatch.setattr(runtime, "persist", lambda *_: True)
    monkeypatch.setattr(runtime, "deliver", fake_deliver)
    if delivery_fails:
        with pytest.raises(runtime.RuntimeDeliveryFailure):
            runtime.execute("monitor")
        assert not (runtime.STATE / "monitor/latest_persisted.json").exists()
    else:
        runtime.execute("monitor")
        receipt = json.loads((runtime.STATE / "monitor/latest_persisted.json").read_text())
        assert receipt == {
            "run_id": "monitor-test", "event_count": 1,
            "status": "PERSISTED_AND_DELIVERED",
        }


def test_monitor_event_without_outbox_cannot_claim_delivery(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime, "REPO", tmp_path)
    monkeypatch.setattr(runtime, "STATE", tmp_path / "state")
    tracker = tmp_path / "tracker.xlsx"
    tracker.write_bytes(b"before")
    monkeypatch.setattr(runtime, "TRACKER", tracker)
    heartbeat = runtime.STATE / "monitor/latest_status.json"
    heartbeat.parent.mkdir(parents=True)
    heartbeat.write_text(json.dumps({"status": "MONITOR_OK", "event_count": 0}))
    monkeypatch.setattr(runtime, "require_live_preflight", lambda: None)

    def fake_worker(command, **_kwargs):
        if command == ["python", "agent/position_monitor.py"]:
            heartbeat.write_text(json.dumps({
                "run_id": "monitor-test", "status": "MONITOR_OK", "event_count": 1,
            }))
            tracker.write_bytes(b"tp1-saved")

    monkeypatch.setattr(runtime, "worker", fake_worker)
    monkeypatch.setattr(runtime, "persist", lambda *_: pytest.fail("Missing outbox persisted"))
    with pytest.raises(RuntimeError, match="no notification outbox"):
        runtime.execute("monitor")
    assert not (runtime.STATE / "monitor/latest_persisted.json").exists()


def test_monitor_rejects_stale_heartbeat(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime, "REPO", tmp_path)
    monkeypatch.setattr(runtime, "STATE", tmp_path / "state")
    tracker = tmp_path / "tracker.xlsx"
    tracker.write_bytes(b"unchanged")
    monkeypatch.setattr(runtime, "TRACKER", tracker)
    heartbeat = runtime.STATE / "monitor/latest_status.json"
    heartbeat.parent.mkdir(parents=True)
    heartbeat.write_text(json.dumps({"status": "MONITOR_OK", "event_count": 0}))
    monkeypatch.setattr(runtime, "require_live_preflight", lambda: None)
    monkeypatch.setattr(runtime, "worker", lambda *args, **kwargs: None)
    monkeypatch.setattr(runtime, "persist", lambda *_: pytest.fail("Stale monitor persisted"))

    with pytest.raises(RuntimeError, match="fresh heartbeat"):
        runtime.execute("monitor")


@pytest.mark.parametrize("restored", [False, True])
def test_monitor_preflight_never_dispatches_a_prior_or_restored_batch(tmp_path, monkeypatch, restored):
    # Same preflight as the regular runner, with a disposable backend and no Git, workers or transport.
    def forbidden(*args, **kwargs):
        pytest.fail("Unresolved monitor delivery crossed a publication boundary")

    monkeypatch.setenv("MARKET_LENS_HETZNER_WRITER_ENABLED", "true")
    monkeypatch.setenv("MARKET_LENS_OLD_WRITERS_DISABLED", "true")
    monkeypatch.setattr(runtime, "STATE", tmp_path)
    monkeypatch.setattr(runtime, "TRACKER", tmp_path / "fixture.xlsx")
    runtime.TRACKER.touch()
    (tmp_path / "deployed_revision").write_text("fixture")
    outbox = tmp_path / "outbox/monitor.json"
    outbox.parent.mkdir()
    content = json.dumps({"schema_version": 1, "delivery_state": "READY", "events": [{}]})
    if not restored:
        outbox.write_text(content)

    class Backend:
        root = tmp_path / "checkpoints"

        def recover(self):
            assert restored and not outbox.exists()
            outbox.write_text(content)
            return {}

        receipts_changed = forbidden

    monkeypatch.setattr(runtime, "archive_enabled", lambda: True)
    monkeypatch.setattr(runtime, "Checkpoints", lambda *_: Backend())
    monkeypatch.setattr(runtime, "output", lambda *args: "same" if args[1] == "rev-parse" else "")
    for name in ("run", "worker", "deliver", "persist_notification_receipts"):
        monkeypatch.setattr(runtime, name, forbidden)
    with pytest.raises(RuntimeError, match="manual reconciliation"):
        runtime.require_live_preflight()
    assert outbox.read_text() == content
